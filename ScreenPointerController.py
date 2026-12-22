# Copyright (C) 2026 AG Projects. See LICENSE for details.
#
"""Remote pointer on a shared screen -- the call side.

Wire format and geometry are in ScreenPointer.py. This module:

  * advertises our capabilities when a call starts, and records the peer's;
  * tells the peer when we start/stop sending a screen ("My screen" capture
    device on a call with video) and records when the peer does;
  * runs the screen request handshake: asks the peer for its screen, and
    prompts when the peer asks for ours -- accepting switches the video
    device to the screen and puts the previous camera back when the call or
    its video ends;
  * as the SHARER, draws the pointers the peer sends over the display being
    captured (PointerOverlay) and acks them;
  * as the VIEWER, sends pointers for VideoWindowController and reports the
    acks back to it;
  * keeps the encoder of the calls going on at the size of what is sent,
    without renegotiating (VideoStream.set_encoder_size): the screen at
    SCREEN_RESOLUTION, a camera at the resolution picked in the video
    window's Resolution menu;
  * keeps a bar with a Stop Sharing button on the shared display for as long
    as the screen goes out in a call or a video room (ScreenSharingBar).

Per-call state lives here, keyed by the sipsimple Session, not in the video
window, so it survives the window being closed and reopened mid-call.
VideoWindowController listens for BlinkScreenPointerDidChange,
BlinkScreenPointerGotAck, BlinkScreenShareRequestDidResolve (data.result is
accepted, rejected or timeout) and BlinkScreenPointerNotice (data.text), all
posted with the Session as sender.
"""

from AppKit import (NSAlert,
                    NSAlertFirstButtonReturn,
                    NSApp,
                    NSBackingStoreBuffered,
                    NSButton,
                    NSColor,
                    NSFont,
                    NSFontAttributeName,
                    NSForegroundColorAttributeName,
                    NSLineBreakByTruncatingTail,
                    NSPanel,
                    NSScreen,
                    NSScreenSaverWindowLevel,
                    NSStatusWindowLevel,
                    NSTextField,
                    NSView,
                    NSWindow,
                    NSWindowCollectionBehaviorCanJoinAllSpaces,
                    NSWindowCollectionBehaviorFullScreenAuxiliary,
                    NSWindowCollectionBehaviorIgnoresCycle,
                    NSWindowCollectionBehaviorStationary,
                    NSWindowSharingNone,
                    NSWindowStyleMaskBorderless,
                    NSWindowStyleMaskNonactivatingPanel)
from Foundation import NSBezierPath, NSLocalizedString, NSMakePoint, NSMakeRect, NSObject, NSProcessInfo, NSString
from Quartz import (CABasicAnimation,
                    CACurrentMediaTime,
                    CAAnimationGroup,
                    CALayer,
                    CAMediaTimingFunction,
                    CATransaction,
                    CGColorCreateGenericRGB,
                    CGDisplayMirrorsDisplay,
                    CGGetActiveDisplayList,
                    CGMainDisplayID,
                    kCAFillModeForwards,
                    kCAMediaTimingFunctionEaseOut)

from application.notification import IObserver, NotificationCenter, NotificationData
from application.python import Null
from application.python.types import Singleton
from sipsimple.application import SIPApplication
from sipsimple.configuration.datatypes import VideoResolution
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import Engine
from sipsimple.threading import run_in_thread
from zope.interface import implementer

import objc
import time

import ScreenPointer
from BlinkLogger import BlinkLogger
from util import call_later, checkValidPhoneNumber, run_in_gui_thread


__all__ = ['ScreenPointerManager', 'PointerEchoView', 'select_video_device',
           'screen_choices', 'CAMERA_RESOLUTIONS', 'can_resize_encoder', 'screen_is_video_device',
           'leave_screen_at_start', 'device_after_wake']


MARKER_RADIUS = 26.0
DOT_RADIUS = 9.0
PULSE_SECONDS = 0.38
PULSES = 2
FADE_SECONDS = 0.2
PENDING_CLICK_TTL = 5.0         # seconds a sent click waits for its ack
NSModalResponseAbort = -1001

# A screen is sent sharper than a camera: captured and encoded at this size
# and bitrate while it is shared, during the call (no renegotiation: the
# encoder is reopened at the new size, see VideoStream.set_encoder_size).
SCREEN_RESOLUTION = '1280x720'
SCREEN_BITRATE = 1.5e6          # bits per second

# Camera resolutions offered in the video window: (size, label, Mbps the
# camera is sent at, H.264 level new calls offer for it). Changing it
# applies to the calls going on at once.
CAMERA_RESOLUTIONS = [('640x480', '480p', 0.8, '3.0'),
                      ('1280x720', '720p', 1.5, '3.1'),
                      ('1920x1080', '1080p', 2.5, '4.0')]


def can_resize_encoder():
    """The SIP SIMPLE core changes the encoder size during a call."""
    try:
        from sipsimple.streams.rtp.video import VideoStream
    except ImportError:
        return False
    return hasattr(VideoStream, 'set_encoder_size')


def select_video_device(device):
    """Select the video device with one settings change: the screen is
    captured at SCREEN_RESOLUTION, a camera gets back the resolution it had
    before the screen. Devices > Video Camera and the video window's camera
    menu both come here."""
    manager = ScreenPointerManager()
    manager.waiting_for_camera = False      # chosen by the user, None included
    manager.select_device(device)


def screen_is_video_device():
    """My screen is what is sent at the moment, not a camera."""
    return _local_screen_index() is not None


def leave_screen_at_start():
    """Blink never starts on the screen: it would be sent in the next video
    call without anybody choosing it. True when the device was changed."""
    return ScreenPointerManager().leave_screen('at start')


def device_after_wake(device):
    """The video device to open after the computer slept: device, or a camera
    (None without one) when that was the screen."""
    if not ScreenPointer.is_screen_device(device):
        return device
    return ScreenPointerManager().camera_for_screen(device, 'after wake')


class _CallState(object):
    def __init__(self):
        self.peer_capabilities = None       # None: the peer never advertised
        self.peer_sharing = False
        self.peer_in_app = True
        self.capabilities_sent = False
        self.sharing_signalled = False      # we told the peer 'start'
        self.pending_clicks = {}            # t -> (nx, ny, sent_at)
        self.last_drawn_click = None
        # screen request, ours
        self.request_id = None
        # screen request, the peer's
        self.handled_requests = set()
        self.prompt = None                  # (request_id, alert, parent window)
        self.awaiting_share = False         # accepted, the screen is not on yet
        self.device_before_share = None     # settings.video.device to put back
        self.started_on_screen = False      # the call started on the screen: it stays the device
        self.encoder = None                 # (w, h, bps) the video is encoded at, None: unknown


def _content_of(data):
    """(content_type, body) of an in-dialog MESSAGE, looking inside CPIM."""
    headers = data.headers or {}
    header = headers.get('Content-Type')
    if header is None:
        return None, None
    content_type = (getattr(header, 'content_type', None) or str(header)).lower()
    body = data.body
    if content_type == 'message/cpim':
        try:
            from sipsimple.streams.msrp.chat import CPIMPayload
            payload = CPIMPayload.decode(body)
        except Exception:
            return None, None
        return (payload.content_type or '').lower(), payload.content
    return content_type, body


def _video_streams(session):
    """The established video streams of a call whose encoder can be resized."""
    return [stream for stream in (session.streams or []) if stream.type == 'video'
            and getattr(stream, 'state', None) == 'ESTABLISHED' and hasattr(stream, 'set_encoder_size')]


def _video_established(session):
    return any(stream.type == 'video' and getattr(stream, 'state', None) == 'ESTABLISHED'
               for stream in (session.streams or []))


def _local_screen_index():
    device = getattr(SIPApplication, 'video_device', None)
    if device is None:
        return None
    try:
        return ScreenPointer.screen_index(device.real_name)
    except Exception:
        return None


def _screen_devices():
    try:
        devices = Engine().video_devices
    except Exception:
        return []
    return sorted((device for device in devices if ScreenPointer.is_screen_device(device)),
                  key=ScreenPointer.screen_index)


def screen_choices():
    """[(device, display name or None)] of the displays that can be shared,
    the main one first."""
    choices = []
    for device in _screen_devices():
        screen = _screen_for_index(ScreenPointer.screen_index(device))
        try:
            name = screen.localizedName() if screen is not None else None
        except Exception:
            name = None
        choices.append((device, name))
    return choices


def _capture_letterboxes():
    # avf_dev.m asks ScreenCaptureKit to keep the display's aspect ratio,
    # which it only can from macOS 14 on; before that the display is scaled
    # to the frame.
    try:
        return NSProcessInfo.processInfo().operatingSystemVersion().majorVersion >= 14
    except Exception:
        return False


def _screen_for_index(index):
    """The NSScreen avf_dev.m names "My screen <index+1>": main display
    first, then the other active displays that do not mirror another."""
    try:
        error, displays, count = CGGetActiveDisplayList(16, None, None)
    except Exception:
        return None
    if error or not displays:
        return None
    displays = list(displays[:count])
    main = CGMainDisplayID()
    ordered = [display for display in displays if display == main]
    ordered += [display for display in displays if display != main and not CGDisplayMirrorsDisplay(display)]
    if index >= len(ordered):
        return None
    for screen in NSScreen.screens():
        try:
            if int(screen.deviceDescription()['NSScreenNumber']) == ordered[index]:
                return screen
        except Exception:
            continue
    return None


class PointerOverlayView(NSView):
    def hitTest_(self, point):
        return None

    def isOpaque(self):
        return False


class PointerOverlay(object):
    """Pulsing marker drawn above everything on the display we share, the
    same marker sylk-mobile's PointerGuideOverlay draws: a blue dot with a
    ring that grows and fades twice, then the whole marker fades out.

    It is a borderless, click-through window, so it is also in the captured
    screen and the viewer sees the marker in the video too.
    """

    def __init__(self):
        self.window = None
        self.marker = None
        self.generation = 0

    def _window_for(self, screen):
        window = self.window
        if window is None:
            window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(0, 0, 100, 100), NSWindowStyleMaskBorderless, NSBackingStoreBuffered, False)
            window.setReleasedWhenClosed_(False)
            window.setOpaque_(False)
            window.setBackgroundColor_(NSColor.clearColor())
            window.setHasShadow_(False)
            window.setIgnoresMouseEvents_(True)
            window.setLevel_(NSScreenSaverWindowLevel)
            window.setCollectionBehavior_(NSWindowCollectionBehaviorCanJoinAllSpaces |
                                          NSWindowCollectionBehaviorStationary |
                                          NSWindowCollectionBehaviorFullScreenAuxiliary |
                                          NSWindowCollectionBehaviorIgnoresCycle)
            view = PointerOverlayView.alloc().initWithFrame_(NSMakeRect(0, 0, 100, 100))
            view.setWantsLayer_(True)
            window.setContentView_(view)
            self.window = window
        if window.frame() != screen.frame():
            window.setFrame_display_(screen.frame(), False)
        return window

    def show(self, screen, sx, sy):
        """sx/sy normalized on the screen, origin top-left."""
        window = self._window_for(screen)
        root = window.contentView().layer()
        if root is None:
            return
        size = screen.frame().size
        x = sx * size.width
        y = (1.0 - sy) * size.height

        blue = CGColorCreateGenericRGB(33 / 255.0, 150 / 255.0, 243 / 255.0, 1.0)
        blue_fill = CGColorCreateGenericRGB(33 / 255.0, 150 / 255.0, 243 / 255.0, 0.92)
        diameter = 2 * MARKER_RADIUS

        CATransaction.begin()
        CATransaction.setDisableActions_(True)
        try:
            if self.marker is not None:
                self.marker.removeFromSuperlayer()
            marker = CALayer.layer()
            marker.setFrame_(((x - MARKER_RADIUS, y - MARKER_RADIUS), (diameter, diameter)))
            ring = CALayer.layer()
            ring.setFrame_(((0, 0), (diameter, diameter)))
            ring.setCornerRadius_(MARKER_RADIUS)
            ring.setBorderWidth_(3.0)
            ring.setBorderColor_(blue)
            ring.setOpacity_(0.0)       # model value once the pulses are over
            dot = CALayer.layer()
            dot.setFrame_(((MARKER_RADIUS - DOT_RADIUS, MARKER_RADIUS - DOT_RADIUS), (2 * DOT_RADIUS, 2 * DOT_RADIUS)))
            dot.setCornerRadius_(DOT_RADIUS)
            dot.setBackgroundColor_(blue_fill)
            marker.addSublayer_(ring)
            marker.addSublayer_(dot)
            root.addSublayer_(marker)
            self.marker = marker
        finally:
            CATransaction.commit()

        grow = CABasicAnimation.animationWithKeyPath_('transform.scale')
        grow.setFromValue_(0.6)
        grow.setToValue_(2.3)
        fade = CABasicAnimation.animationWithKeyPath_('opacity')
        fade.setFromValue_(0.9)
        fade.setToValue_(0.0)
        pulse = CAAnimationGroup.animation()
        pulse.setAnimations_([grow, fade])
        pulse.setDuration_(PULSE_SECONDS)
        pulse.setRepeatCount_(PULSES)
        pulse.setTimingFunction_(CAMediaTimingFunction.functionWithName_(kCAMediaTimingFunctionEaseOut))
        ring.addAnimation_forKey_(pulse, 'pulse')

        vanish = CABasicAnimation.animationWithKeyPath_('opacity')
        vanish.setFromValue_(1.0)
        vanish.setToValue_(0.0)
        vanish.setBeginTime_(marker.convertTime_fromLayer_(CACurrentMediaTime(), None) + PULSE_SECONDS * PULSES)
        vanish.setDuration_(FADE_SECONDS)
        vanish.setFillMode_(kCAFillModeForwards)
        vanish.setRemovedOnCompletion_(False)
        marker.addAnimation_forKey_(vanish, 'vanish')

        window.orderFrontRegardless()

        self.generation += 1
        generation = self.generation
        call_later(PULSE_SECONDS * PULSES + FADE_SECONDS + 0.1, self._expire, generation)

    def _expire(self, generation):
        if generation != self.generation:
            return      # a newer click took over
        self.hide()

    def hide(self):
        if self.marker is not None:
            self.marker.removeFromSuperlayer()
            self.marker = None
        if self.window is not None:
            self.window.orderOut_(None)


# The bar shown while the screen is shared.
SHARING_BAR_HEIGHT = 40.0
SHARING_BAR_PADDING = 14.0
SHARING_BAR_GAP = 12.0
SHARING_BAR_DOT = 10.0
SHARING_BAR_TOP = 8.0           # under the menu bar
SHARING_BAR_MAX_LABEL_W = 460.0
SHARING_BAR_STOP_TIMEOUT = 8.0  # the button is offered again after this


class ScreenSharingBarView(NSView):
    def drawRect_(self, rect):
        bounds = self.bounds()
        NSColor.colorWithCalibratedWhite_alpha_(0.11, 0.96).set()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(bounds, 10.0, 10.0).fill()
        NSColor.systemRedColor().set()
        NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(SHARING_BAR_PADDING, (bounds.size.height - SHARING_BAR_DOT) / 2.0,
                       SHARING_BAR_DOT, SHARING_BAR_DOT)).fill()

    def mouseDownCanMoveWindow(self):
        return True


class ScreenSharingStopButton(NSButton):
    """Drawn here: a stock button is greyed in a window that is never key."""

    @objc.python_method
    def attributes(self):
        return {NSFontAttributeName: NSFont.boldSystemFontOfSize_(12.0),
                NSForegroundColorAttributeName: NSColor.whiteColor()}

    @objc.python_method
    def textSize(self):
        return NSString.stringWithString_(self.title()).sizeWithAttributes_(self.attributes())

    def acceptsFirstMouse_(self, event):
        return True     # Blink is usually not the active application here

    def mouseDownCanMoveWindow(self):
        return False

    def drawRect_(self, rect):
        bounds = self.bounds()
        color = NSColor.systemRedColor() if self.isEnabled() else NSColor.grayColor()
        color.set()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(bounds, 6.0, 6.0).fill()
        if self.isHighlighted():
            NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.25).set()
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(bounds, 6.0, 6.0).fill()
        size = self.textSize()
        NSString.stringWithString_(self.title()).drawAtPoint_withAttributes_(
            NSMakePoint((bounds.size.width - size.width) / 2.0, (bounds.size.height - size.height) / 2.0),
            self.attributes())


class ScreenSharingBar(NSObject):
    """'You are sharing your screen with X  [Stop Sharing]', above everything
    on the shared display, on every Space and over full screen applications.

    The call window is minimized while the screen is shared and macOS 13 has
    no sharing indicator of its own (macOS 14 brought one), so this is what
    tells the user that the screen is visible, and how to stop. It can be
    moved, not closed.
    """
    panel = None
    label = None
    button = None
    callback = None
    shown = None            # (text, screen frame) laid out for
    generation = 0

    @objc.python_method
    def _build(self):
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 300, SHARING_BAR_HEIGHT),
            NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel, NSBackingStoreBuffered, False)
        panel.setReleasedWhenClosed_(False)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setCanHide_(False)        # Hide Blink must not hide it
        panel.setMovableByWindowBackground_(True)
        panel.setBecomesKeyOnlyIfNeeded_(True)
        panel.setLevel_(NSStatusWindowLevel)
        panel.setCollectionBehavior_(NSWindowCollectionBehaviorCanJoinAllSpaces |
                                     NSWindowCollectionBehaviorStationary |
                                     NSWindowCollectionBehaviorFullScreenAuxiliary |
                                     NSWindowCollectionBehaviorIgnoresCycle)
        # Kept out of the shared picture where macOS still honours this
        panel.setSharingType_(NSWindowSharingNone)
        view = ScreenSharingBarView.alloc().initWithFrame_(NSMakeRect(0, 0, 300, SHARING_BAR_HEIGHT))
        panel.setContentView_(view)

        label = NSTextField.labelWithString_('')
        label.setFont_(NSFont.systemFontOfSize_(13.0))
        label.setTextColor_(NSColor.whiteColor())
        label.cell().setLineBreakMode_(NSLineBreakByTruncatingTail)
        view.addSubview_(label)

        button = ScreenSharingStopButton.alloc().initWithFrame_(NSMakeRect(0, 0, 100, 26))
        button.setBordered_(False)
        button.setTarget_(self)
        button.setAction_('userClickedStop:')
        view.addSubview_(button)
        self.panel, self.label, self.button = panel, label, button

    @objc.python_method
    def show(self, screen, text, callback):
        if self.panel is None:
            self._build()
        self.callback = callback
        frame = screen.frame()
        key = (text, (frame.origin.x, frame.origin.y, frame.size.width, frame.size.height))
        visible = self.panel.isVisible()
        if visible and key == self.shown:
            return
        moved = not visible or self.shown is None or self.shown[1] != key[1]
        self.shown = key
        if not visible:
            self._offerStop()
        self.label.setStringValue_(text)
        self._layout()
        if moved:
            # Under the menu bar, centred; else it stays where the user put it
            area = screen.visibleFrame()
            size = self.panel.frame().size
            self.panel.setFrameOrigin_(NSMakePoint(
                area.origin.x + (area.size.width - size.width) / 2.0,
                area.origin.y + area.size.height - size.height - SHARING_BAR_TOP))
        self.panel.orderFrontRegardless()

    @objc.python_method
    def _layout(self):
        self.label.sizeToFit()
        size = self.label.frame().size
        label_w = min(size.width, SHARING_BAR_MAX_LABEL_W)
        button_w = self.button.textSize().width + 24.0
        x = SHARING_BAR_PADDING + SHARING_BAR_DOT + SHARING_BAR_GAP
        self.label.setFrame_(NSMakeRect(x, (SHARING_BAR_HEIGHT - size.height) / 2.0, label_w, size.height))
        x += label_w + SHARING_BAR_GAP
        self.button.setFrame_(NSMakeRect(x, (SHARING_BAR_HEIGHT - 26.0) / 2.0, button_w, 26.0))
        width = x + button_w + SHARING_BAR_PADDING / 2.0
        origin = self.panel.frame().origin
        self.panel.setFrame_display_(NSMakeRect(origin.x, origin.y, width, SHARING_BAR_HEIGHT), True)
        self.panel.contentView().setNeedsDisplay_(True)
        self.panel.invalidateShadow()

    @objc.python_method
    def _offerStop(self):
        self.generation += 1
        self.button.setTitle_(NSLocalizedString("Stop Sharing", "Button title"))
        self.button.setEnabled_(True)

    @objc.python_method
    def _stopTimedOut(self, generation):
        if generation == self.generation and self.panel.isVisible():
            self._offerStop()
            self._layout()

    def userClickedStop_(self, sender):
        # The capture closes in another thread: the bar goes when it did
        self.generation += 1
        self.button.setTitle_(NSLocalizedString("Stopping\u2026", "Button title"))
        self.button.setEnabled_(False)
        self._layout()
        call_later(SHARING_BAR_STOP_TIMEOUT, self._stopTimedOut, self.generation)
        if self.callback is not None:
            self.callback()

    @objc.python_method
    def hide(self):
        self.shown = None
        if self.panel is not None and self.panel.isVisible():
            self.panel.orderOut_(None)


class PointerEchoView(NSView):
    """The viewer's confirmation: a green ring where the click the sharer
    acked landed. Laid over the remote video view, click-through."""

    point = None

    def hitTest_(self, point):
        return None

    def isOpaque(self):
        return False

    def drawRect_(self, rect):
        if self.point is None:
            return
        x, y = self.point
        radius = 11.0
        oval = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x - radius, y - radius, 2 * radius, 2 * radius))
        NSColor.colorWithCalibratedRed_green_blue_alpha_(76 / 255.0, 175 / 255.0, 80 / 255.0, 0.35).setFill()
        oval.fill()
        oval.setLineWidth_(3.0)
        NSColor.colorWithCalibratedRed_green_blue_alpha_(76 / 255.0, 175 / 255.0, 80 / 255.0, 1.0).setStroke()
        oval.stroke()


@implementer(IObserver)
class ScreenPointerManager(object, metaclass=Singleton):

    def __init__(self):
        self.calls = {}
        self.overlay = None
        self.sharing_bar = None
        self.sharing_bar_on = False
        self.rooms = {}             # video room window -> room title
        self.resolution_before_screen = None    # str(settings.video.resolution) to put back
        self.waiting_for_camera = False         # no video because there was only the screen
        self.last_rescue = None                 # (camera, time) we left the screen for
        # The last camera used: the screen shared in a call that did not
        # start on it is not remembered as the video device after the call.
        try:
            device = SIPSimpleSettings().video.device
            self.last_camera = None if ScreenPointer.is_screen_device(device) else device
        except Exception:
            self.last_camera = None
        self.notification_center = NotificationCenter()
        for name in ('SIPSessionDidStart', 'SIPSessionDidEnd', 'SIPSessionDidFail',
                     'SIPSessionGotMessage', 'MediaStreamDidStart', 'MediaStreamDidEnd',
                     'VideoDeviceDidChangeCamera', 'VideoDevicesDidChange', 'VideoDeviceDidStop',
                     'SIPApplicationWillEnd'):
            self.notification_center.add_observer(self, name=name)

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        try:
            handler(notification.sender, notification.data)
        except Exception as e:
            BlinkLogger().log_error('[pointer] %s handler failed: %s' % (notification.name, e))
        self.update_sharing_bar()

    # --- queries for the video window ------------------------------------------

    def can_point(self, session):
        """The peer is sending its screen and draws the pointers we send."""
        state = self.calls.get(session)
        return bool(state is not None and state.peer_sharing and state.peer_capabilities
                    and ScreenPointer.CAP_POINTER in state.peer_capabilities)

    def supports_screen_request(self, session):
        """The peer advertised that it can be asked for its screen."""
        state = self.calls.get(session)
        capabilities = (state.peer_capabilities or []) if state is not None else []
        return ScreenPointer.CAP_SCREEN_SHARING in capabilities and ScreenPointer.CAP_SCREEN_REQUEST in capabilities

    def can_request_screen(self, session):
        """The peer can send a screen and understands being asked, the call has
        video, and neither side is sharing already."""
        state = self.calls.get(session)
        return bool(state is not None and self.supports_screen_request(session)
                    and session.state == 'connected' and _video_established(session)
                    and not state.peer_sharing and not state.sharing_signalled)

    def screen_request_pending(self, session):
        state = self.calls.get(session)
        return state is not None and state.request_id is not None

    def send_screen_request(self, session):
        state = self.calls.get(session)
        if state is None or state.request_id is not None or not self.can_request_screen(session):
            return False
        request_id, body = ScreenPointer.build_request()
        state.request_id = request_id
        self._send(session, ScreenPointer.SCREEN_SHARING_CONTENT_TYPE, body)
        BlinkLogger().log_info('[screen-request] asked %s for the screen (%s)' % (session.remote_identity.uri, request_id))
        call_later(ScreenPointer.REQUEST_TTL, self._request_expired, session, request_id)
        self._changed(session)
        return True

    def peer_in_app(self, session):
        state = self.calls.get(session)
        return state is None or state.peer_in_app

    def send_pointer(self, session, nx, ny):
        state = self.calls.get(session)
        if state is None or not self.can_point(session) or not state.peer_in_app:
            return None
        t = ScreenPointer.new_click_id()
        now = t / 1000.0
        state.pending_clicks = dict((key, value) for key, value in state.pending_clicks.items()
                                    if now - value[2] < PENDING_CLICK_TTL)
        state.pending_clicks[t] = (nx, ny, now)
        self._send(session, ScreenPointer.POINTER_CONTENT_TYPE, ScreenPointer.build_pointer(nx, ny, t))
        return t

    # --- sending ------------------------------------------------------------------

    @run_in_thread('network-io')
    def _send(self, session, content_type, content):
        try:
            session.send_message(content_type, content)
        except Exception as e:
            BlinkLogger().log_info('[pointer] cannot send %s: %s' % (content_type, e))

    def _eligible(self, session):
        """Not for conferences (the mixer is no client) nor for phone
        numbers (a gateway, which has no use for these), as on sylk-mobile."""
        if getattr(session, 'remote_focus', False):
            return False
        try:
            return not checkValidPhoneNumber(session.remote_identity.uri.user)
        except Exception:
            return True

    def _state(self, session):
        state = self.calls.get(session)
        if state is None:
            state = self.calls[session] = _CallState()
        return state

    def _changed(self, session):
        self.notification_center.post_notification('BlinkScreenPointerDidChange', sender=session)

    def _update_sharing(self, session):
        state = self.calls.get(session)
        if state is None or not self._eligible(session):
            return
        sharing = (session.state == 'connected' and _video_established(session)
                   and _local_screen_index() is not None)
        if sharing == state.sharing_signalled:
            return
        state.sharing_signalled = sharing
        state.last_drawn_click = None
        if sharing:
            state.awaiting_share = False
        self._send(session, ScreenPointer.SCREEN_SHARING_CONTENT_TYPE,
                   ScreenPointer.build_sharing('start' if sharing else 'stop'))
        BlinkLogger().log_info('[pointer] told %s we %s sharing the screen'
                               % (session.remote_identity.uri, 'started' if sharing else 'stopped'))
        if not self._anyone_sharing() and self.overlay is not None:
            self.overlay.hide()

    def _anyone_sharing(self):
        return any(state.sharing_signalled for state in self.calls.values())

    # --- what is sent: device, capture size and encoder size ------------------------

    def select_device(self, device):
        settings = SIPSimpleSettings()
        self._capture_resolution_for(device, settings)
        settings.video.device = device
        settings.save()

    def share_screen(self, session, device=None):
        """Send the screen instead of the camera in a call with video."""
        state = self.calls.get(session)
        if state is None or session.state != 'connected' or not _video_established(session):
            return False
        devices = _screen_devices()
        device = device or (devices[0] if devices else None)
        if device not in devices:
            return False
        try:
            if SIPApplication.video_device.real_name == device:
                return True
        except AttributeError:
            return False
        settings = SIPSimpleSettings()
        if not ScreenPointer.is_screen_device(settings.video.device):
            state.device_before_share = settings.video.device
        state.awaiting_share = True
        BlinkLogger().log_info('[screen sharing] switching video to %s' % device)
        self.select_device(device)
        return True

    def stop_sharing(self):
        """Back to the camera used before the screen, in every call and room."""
        previous = next((state.device_before_share for state in self.calls.values()
                         if state.device_before_share is not None), None)
        for state in self.calls.values():
            state.device_before_share = None
            state.awaiting_share = False
        device = self._camera_after_screen(previous)
        BlinkLogger().log_info('[screen sharing] stopped by the user, video back to %s' % device)
        self.select_device(device)

    def _camera_after_screen(self, previous=None):
        """Never the screen again: 'system_default' and a name that is gone
        can resolve to it when there is no camera. None is no video device."""
        try:
            cameras = [device for device in Engine().video_devices
                       if device not in (None, 'system_default') and not ScreenPointer.is_screen_device(device)]
        except Exception:
            cameras = []
        for device in (previous, self.last_camera):
            if device in cameras or (device == 'system_default' and cameras):
                return device
        return cameras[0] if cameras else None

    def camera_for_screen(self, device, when):
        """The camera to use instead of the screen (device) nobody chose to
        send, by name: 'system_default' can be the screen again. None, no
        video, without a camera; the first one plugged in is then used."""
        try:
            available = list(Engine().video_devices)
        except Exception:
            available = []
        cameras = sorted(name for name in available
                         if name not in (None, 'system_default') and not ScreenPointer.is_screen_device(name)
                         and 'colorbar' not in name.lower() and 'null' not in name.lower())
        camera = self.last_camera if self.last_camera in cameras else (cameras[0] if cameras else None)
        now = time.time()
        if camera is not None and self.last_rescue is not None:
            tried, at = self.last_rescue
            if tried == camera and now - at < 15:
                # It did not open and the device fell back to the screen
                BlinkLogger().log_info('[video] camera %s cannot be opened' % camera)
                camera = None
        self.last_rescue = (camera, now) if camera is not None else None
        self.waiting_for_camera = camera is None
        BlinkLogger().log_info('[video] %s: the video device is %s and nobody chose to share it, using %s (available: %s)'
                               % (when, device, camera or 'no video', ', '.join(str(name) for name in available) or 'none'))
        return camera

    def leave_screen(self, when):
        try:
            device = SIPApplication.video_device.real_name
        except AttributeError:
            return False
        if not ScreenPointer.is_screen_device(device):
            return False
        self.select_device(self.camera_for_screen(device, when))
        return True

    def _NH_VideoDevicesDidChange(self, sender, data):
        if not self.waiting_for_camera or SIPSimpleSettings().video.device is not None:
            return
        cameras = [name for name in data.new_devices
                   if name not in (None, 'system_default') and not ScreenPointer.is_screen_device(name)
                   and 'colorbar' not in name.lower() and 'null' not in name.lower()]
        if not cameras:
            return
        camera = self.last_camera if self.last_camera in cameras else sorted(cameras)[0]
        self.waiting_for_camera = False
        BlinkLogger().log_info('[video] camera %s is available, using it' % camera)
        self.select_device(camera)

    # --- the bar shown while sharing ------------------------------------------------

    def set_room(self, window, title):
        """A video room window is open (title), or gone (None): the screen is
        sent to the room when it is the video device."""
        if title is None:
            self.rooms.pop(window, None)
        else:
            self.rooms[window] = title
        self.update_sharing_bar()

    def update_sharing_bar(self):
        try:
            self._update_sharing_bar()
        except Exception as e:
            BlinkLogger().log_error('[screen sharing] cannot update the sharing bar: %s' % e)

    def _update_sharing_bar(self):
        index = _local_screen_index()
        names = []
        if index is not None:
            names = [self._peer_name(session) for session in self.calls
                     if session.state == 'connected' and _video_established(session)]
            names += list(self.rooms.values())
        if not names:
            self.sharing_bar_on = False
            if self.sharing_bar is not None:
                self.sharing_bar.hide()
            return
        if len(names) == 1:
            text = NSLocalizedString("You are sharing your screen with %s", "Label") % names[0]
        else:
            text = NSLocalizedString("You are sharing your screen in %d calls", "Label") % len(names)
        screen = _screen_for_index(index) or NSScreen.mainScreen()
        if screen is None:
            return
        if self.sharing_bar is None:
            self.sharing_bar = ScreenSharingBar.alloc().init()
        self.sharing_bar.show(screen, text, self.stop_sharing)
        if not self.sharing_bar_on:
            self.sharing_bar_on = True
            NSApp.delegate().contactsWindowController.hideEmptyMessagesPane('screen sharing started')

    def _capture_resolution_for(self, device, settings):
        """Set the capture resolution for device (not saved): the screen's,
        or what the camera had before it. True when it changed."""
        if device and ScreenPointer.is_screen_device(device):
            if str(settings.video.resolution) == SCREEN_RESOLUTION:
                return False
            if self.resolution_before_screen is None:
                self.resolution_before_screen = str(settings.video.resolution)
            settings.video.resolution = VideoResolution(SCREEN_RESOLUTION)
            return True
        before, self.resolution_before_screen = self.resolution_before_screen, None
        if before is None or str(settings.video.resolution) == before:
            return False
        settings.video.resolution = VideoResolution(before)
        return True

    def camera_resolution(self):
        """The camera resolution as 'WxH', the one before the screen while it is shared."""
        if self.resolution_before_screen is not None:
            return self.resolution_before_screen
        return str(SIPSimpleSettings().video.resolution)

    def set_camera_resolution(self, resolution):
        """Send the camera at another resolution (one of CAMERA_RESOLUTIONS),
        in the calls going on too. While the screen is shared it is kept for
        when the camera is back. False when it is refused."""
        settings = SIPSimpleSettings()
        try:
            device = SIPApplication.video_device.real_name
        except AttributeError:
            device = None
        BlinkLogger().log_info('[video] camera resolution %s requested, it is %s (device %s, setting %s)'
                               % (resolution, self.camera_resolution(), device, settings.video.device))
        for size, label, bitrate, level in CAMERA_RESOLUTIONS:
            if size == str(resolution):
                break
        else:
            BlinkLogger().log_info('[video] camera resolution %s refused: not one of %s'
                                   % (resolution, ', '.join(entry[0] for entry in CAMERA_RESOLUTIONS)))
            return False
        if _local_screen_index() is not None:
            # _capture_resolution_for() applies it with the next camera
            self.resolution_before_screen = size
            settings.video.max_bitrate = bitrate
            settings.video.h264.level = level
            settings.save()
            BlinkLogger().log_info('[video] %s is being sent, not a camera: %s is kept for the camera' % (device, size))
            return True
        settings.video.resolution = VideoResolution(size)
        settings.video.max_bitrate = bitrate
        settings.video.h264.level = level       # what new calls offer
        settings.save()     # the camera reopens at the new size
        BlinkLogger().log_info('[video] camera resolution %s (%s, %.1f Mbps)' % (size, label, bitrate))
        self._resize_encoders()
        return True

    def _log_capture(self, camera):
        """What the camera really opened at: the SDK's port and, for a camera
        of this Mac, the format AVFoundation runs it in."""
        try:
            if SIPApplication.video_device.producer is not camera or camera.closed or camera.real_name is None:
                return
            name = camera.real_name
            asked = str(SIPSimpleSettings().video.resolution)
            text = '[video] %s opened at %dx%d, asked for %s' % ((name,) + tuple(camera.framesize) + (asked,))
        except Exception as e:
            BlinkLogger().log_info('[video] cannot tell the size the camera opened at: %s' % e)
            return
        if not ScreenPointer.is_screen_device(name):
            try:
                from AVFoundation import AVCaptureDevice, AVMediaTypeVideo, CMVideoFormatDescriptionGetDimensions
                for device in AVCaptureDevice.devicesWithMediaType_(AVMediaTypeVideo):
                    if device.localizedName() == name:
                        size = CMVideoFormatDescriptionGetDimensions(device.activeFormat().formatDescription())
                        text += ', camera format %dx%d' % (size.width, size.height)
                        break
            except Exception as e:
                text += ', camera format unknown (%s)' % e
        BlinkLogger().log_info(text)

    @staticmethod
    def _encoder_target():
        """(w, h, bps) to encode at: the screen's while it is shared, the
        video settings' otherwise."""
        if _local_screen_index() is not None:
            size = VideoResolution(SCREEN_RESOLUTION)
            return size.width, size.height, SCREEN_BITRATE
        settings = SIPSimpleSettings()
        size = settings.video.resolution
        bitrate = settings.video.max_bitrate * 1e6 if settings.video.max_bitrate else None
        return size.width, size.height, bitrate

    def _resize_encoders(self, session=None):
        """Bring the encoder of the calls going on (or of one) to the target,
        during the call: the other side gets a keyframe at the new size."""
        width, height, bitrate = target = self._encoder_target()
        for call in ([session] if session is not None else list(self.calls)):
            state = self.calls.get(call)
            if state is None or state.encoder == target:
                continue
            for stream in _video_streams(call):
                try:
                    if stream.set_encoder_size(width, height, bitrate):
                        state.encoder = target
                        BlinkLogger().log_info('[video] %s: encoding at %dx%d, %.1f Mbps'
                                               % (call.remote_identity.uri, width, height, (bitrate or 0) / 1e6))
                except Exception as e:
                    BlinkLogger().log_info('[video] %s: cannot encode at %dx%d: %s'
                                           % (call.remote_identity.uri, width, height, e))

    # --- notifications ----------------------------------------------------------------

    def _NH_SIPSessionDidStart(self, session, data):
        new_call = session not in self.calls
        state = self._state(session)
        if new_call:
            state.started_on_screen = ScreenPointer.is_screen_device(SIPSimpleSettings().video.device)
        if self._eligible(session) and not state.capabilities_sent:
            state.capabilities_sent = True
            capabilities = ScreenPointer.my_capabilities(can_share_screen=bool(_screen_devices()))
            self._send(session, ScreenPointer.CAPABILITIES_CONTENT_TYPE, ScreenPointer.build_capabilities(capabilities))
        self._update_sharing(session)

    def _NH_SIPSessionDidEnd(self, session, data):
        state = self.calls.pop(session, None)
        if state is not None:
            self._dismiss_prompt(state)
            self._restore_device(state)
            self._changed(session)
        if not self._anyone_sharing() and self.overlay is not None:
            self.overlay.hide()

    _NH_SIPSessionDidFail = _NH_SIPSessionDidEnd

    def _NH_MediaStreamDidStart(self, stream, data):
        if stream.type == 'video' and stream.session is not None and stream.session in self.calls:
            # A new stream encodes at the settings of the moment, but above
            # VGA the negotiated H.264 level (3.0 from another Blink) can
            # have clamped it smaller: set it to be sure.
            settings = SIPSimpleSettings()
            size = settings.video.resolution
            current = (size.width, size.height, settings.video.max_bitrate * 1e6 if settings.video.max_bitrate else None)
            self.calls[stream.session].encoder = current if size.width * size.height <= 640 * 480 else None
            self._resize_encoders(stream.session)
            self._update_sharing(stream.session)

    def _NH_MediaStreamDidEnd(self, stream, data):
        session = getattr(stream, 'session', None)
        if stream.type != 'video' or session not in self.calls:
            return
        state = self.calls[session]
        if state.peer_sharing:
            # No video, no screen: the peer may never get to send 'stop'.
            state.peer_sharing = False
            self._changed(session)
        if session.state == 'connected':
            self._update_sharing(session)
        else:
            state.sharing_signalled = False
        self._dismiss_prompt(state)
        state.encoder = None                # a new video stream starts at the settings
        self._restore_device(state)

    def _NH_VideoDeviceDidChangeCamera(self, sender, data):
        # The device was changed somewhere select_video_device() was not
        # used (Preferences, say): fix the capture size, the device reopens
        # and we are back here.
        settings = SIPSimpleSettings()
        try:
            device = SIPApplication.video_device.real_name
            chosen_name = SIPApplication.video_device.name
        except AttributeError:
            device = chosen_name = None
        if ScreenPointer.is_screen_device(device) and not ScreenPointer.is_screen_device(chosen_name):
            # 'system_default' came down to the screen (no camera yet after
            # wake, the camera unplugged): only the user puts the screen on.
            self.leave_screen('device changed')
            return
        call_later(1.5, self._log_capture, data.new_camera)
        if self._capture_resolution_for(device, settings):
            settings.save()
            return
        self._resize_encoders()
        on_screen = _local_screen_index() is not None
        if not on_screen and device:
            # As the user chose it ('system_default' stays that)
            chosen = settings.video.device
            self.last_camera = chosen if chosen and not ScreenPointer.is_screen_device(chosen) else device
        for session, state in list(self.calls.items()):
            self._update_sharing(session)
            if on_screen:
                state.awaiting_share = False
                if (state.device_before_share is None and not state.started_on_screen
                        and self.last_camera is not None):
                    # Screen picked by hand: back to the camera after the call
                    state.device_before_share = self.last_camera
                continue
            if state.awaiting_share:
                # The capture fell back to a camera, on a first run because
                # the Screen Recording permission is not granted yet.
                state.awaiting_share = False
                BlinkLogger().log_info('[screen-request] the screen could not be captured')
                self._notice(session, NSLocalizedString(
                    "Your screen could not be shared. Allow Blink in System Settings > Privacy & Security > Screen Recording, then restart Blink.", "Label"))
                self._restore_device(state)
            else:
                # Back on a camera by hand: nothing left to put back.
                state.device_before_share = None

    def _NH_SIPSessionGotMessage(self, session, data):
        content_type, body = _content_of(data)
        if content_type not in ScreenPointer.CONTENT_TYPES:
            return
        state = self._state(session)
        peer = session.remote_identity.uri

        if content_type == ScreenPointer.CAPABILITIES_CONTENT_TYPE:
            capabilities = ScreenPointer.parse_capabilities(body)
            if capabilities is not None:
                state.peer_capabilities = capabilities
                BlinkLogger().log_info('[pointer] %s advertised: %s' % (peer, ', '.join(capabilities) or '(none)'))
                self._changed(session)

        elif content_type == ScreenPointer.SCREEN_SHARING_CONTENT_TYPE:
            signal = ScreenPointer.parse_sharing_signal(body)
            action = signal['action'] if signal is not None else None
            if action in ('start', 'stop'):
                state.peer_sharing = (action == 'start')
                if state.peer_sharing:
                    state.peer_in_app = True
                    state.request_id = None     # asked or not, the screen is here
                BlinkLogger().log_info('[pointer] %s %sed sharing the screen' % (peer, action))
                self._changed(session)
            elif action == 'request':
                self._got_screen_request(session, state, signal)
            elif action in ('request_accept', 'request_reject'):
                if signal['id'] == state.request_id:
                    state.request_id = None
                    result = 'accepted' if action == 'request_accept' else 'rejected'
                    BlinkLogger().log_info('[screen-request] %s %s our request' % (peer, result))
                    self.notification_center.post_notification('BlinkScreenShareRequestDidResolve', sender=session,
                                                               data=NotificationData(result=result))
                    self._changed(session)

        elif content_type == ScreenPointer.POINTER_CONTENT_TYPE:
            pointer = ScreenPointer.parse_pointer(body)
            if pointer is not None and state.sharing_signalled:
                x, y, t = pointer
                if t is None or t != state.last_drawn_click:
                    state.last_drawn_click = t
                    self._draw(x, y)
                if t is not None:
                    self._send(session, ScreenPointer.POINTER_ACK_CONTENT_TYPE, ScreenPointer.build_ack(t))

        elif content_type == ScreenPointer.POINTER_ACK_CONTENT_TYPE:
            t = ScreenPointer.parse_ack(body)
            click = state.pending_clicks.pop(t, None) if t is not None else None
            if click is not None:
                self.notification_center.post_notification('BlinkScreenPointerGotAck', sender=session,
                                                           data=NotificationData(x=click[0], y=click[1]))

        elif content_type == ScreenPointer.POINTER_VISIBILITY_CONTENT_TYPE:
            in_app = ScreenPointer.parse_visibility(body)
            if in_app is not None:
                state.peer_in_app = in_app
                self._changed(session)

    # --- screen request -------------------------------------------------------------

    def _notice(self, session, text):
        self.notification_center.post_notification('BlinkScreenPointerNotice', sender=session,
                                                   data=NotificationData(text=text))

    def _request_expired(self, session, request_id):
        state = self.calls.get(session)
        if state is None or state.request_id != request_id:
            return
        state.request_id = None
        BlinkLogger().log_info('[screen-request] %s did not answer' % session.remote_identity.uri)
        self.notification_center.post_notification('BlinkScreenShareRequestDidResolve', sender=session,
                                                   data=NotificationData(result='timeout'))
        self._changed(session)

    def _reply(self, session, action, request_id):
        self._send(session, ScreenPointer.SCREEN_SHARING_CONTENT_TYPE,
                   ScreenPointer.build_request_reply(action, request_id))

    def _got_screen_request(self, session, state, signal):
        request_id = signal['id']
        peer = session.remote_identity.uri
        if request_id in state.handled_requests:
            return      # the same MESSAGE delivered twice
        state.handled_requests.add(request_id)
        expires = ScreenPointer.parse_expires(signal['expires'])
        if expires is None or time.time() >= expires:
            BlinkLogger().log_info('[screen-request] dropped a stale request from %s' % peer)
            return
        if state.sharing_signalled:
            self._reply(session, 'request_accept', request_id)
            return
        if not _screen_devices() or not self._eligible(session):
            self._reply(session, 'request_reject', request_id)
            return
        BlinkLogger().log_info('[screen-request] %s asks for our screen (%s)' % (peer, request_id))
        self._dismiss_prompt(state)
        self._prompt(session, state, request_id, expires)

    def _peer_name(self, session):
        try:
            from SessionController import SessionControllersManager
            controller = SessionControllersManager().sessionControllerForSession(session)
            name = controller.titleShort if controller is not None else None
        except Exception:
            name = None
        if not name:
            identity = session.remote_identity
            name = identity.display_name or '%s@%s' % (identity.uri.user, identity.uri.host)
        return name

    def _prompt_window(self, session):
        try:
            from SessionController import SessionControllersManager
            controller = SessionControllersManager().sessionControllerForSession(session)
            video = controller.streamHandlerOfType('video') if controller is not None else None
            window = video.videoWindowController.window() if video is not None and video.videoWindowController else None
            if window is not None and window.isVisible() and window.attachedSheet() is None:
                return window
        except Exception:
            pass
        window = NSApp.delegate().contactsWindowController.window()
        if window is not None and window.attachedSheet() is None:
            return window
        return None

    def _prompt(self, session, state, request_id, expires):
        alert = NSAlert.alloc().init()
        alert.setMessageText_(NSLocalizedString("Share your screen", "Window title"))
        alert.setInformativeText_(NSLocalizedString(
            "%s would like to see your screen.\n\nIf you accept, everything on your screen, notifications and other applications included, becomes visible until you click Stop Sharing in the bar at the top of the screen.", "Label") % self._peer_name(session))
        alert.addButtonWithTitle_(NSLocalizedString("Accept", "Button title"))
        alert.addButtonWithTitle_(NSLocalizedString("Reject", "Button title"))
        parent = self._prompt_window(session)
        state.prompt = (request_id, alert, parent)

        def answered(code):
            if state.prompt is None or state.prompt[0] != request_id:
                return      # expired or dismissed: no reply
            state.prompt = None
            self._answer(session, state, request_id, code == NSAlertFirstButtonReturn)

        NSApp.activateIgnoringOtherApps_(True)
        if parent is not None:
            parent.makeKeyAndOrderFront_(None)
            alert.beginSheetModalForWindow_completionHandler_(parent, answered)
        else:
            answered(alert.runModal())
            return
        call_later(max(0.0, expires - time.time()), self._prompt_expired, state, request_id)

    def _prompt_expired(self, state, request_id):
        if state.prompt is not None and state.prompt[0] == request_id:
            BlinkLogger().log_info('[screen-request] request %s expired unanswered' % request_id)
            self._dismiss_prompt(state)

    def _dismiss_prompt(self, state):
        prompt, state.prompt = state.prompt, None
        if prompt is None:
            return
        request_id, alert, parent = prompt
        try:
            if parent is not None and parent.attachedSheet() is alert.window():
                parent.endSheet_returnCode_(alert.window(), NSModalResponseAbort)
        except Exception as e:
            BlinkLogger().log_info('[screen-request] cannot dismiss the prompt: %s' % e)

    def _answer(self, session, state, request_id, accepted):
        if self.calls.get(session) is not state:
            return      # the call is gone
        if not accepted:
            BlinkLogger().log_info('[screen-request] rejected the request of %s' % session.remote_identity.uri)
            self._reply(session, 'request_reject', request_id)
            return
        self._reply(session, 'request_accept', request_id)
        if state.sharing_signalled:
            return
        BlinkLogger().log_info('[screen-request] accepted the request of %s' % session.remote_identity.uri)
        self.share_screen(session)

    def _NH_VideoDeviceDidStop(self, sender, data):
        # The screen capture ended outside Blink (the Stop of the menu bar's
        # screen sharing item, the display gone). A video room window puts its
        # camera back itself; anything still on the screen a moment later (a
        # SIP call sharing it) goes back to the camera used before.
        if not ScreenPointer.is_screen_device(data.real_name or data.name or ''):
            return
        BlinkLogger().log_info('[screen-request] the screen capture ended (%s)' % data.reason)
        call_later(0.5, self._screen_capture_ended)

    def _screen_capture_ended(self):
        settings = SIPSimpleSettings()
        if not ScreenPointer.is_screen_device(settings.video.device):
            return      # a video room window already put its camera back
        previous = next((state.device_before_share for state in self.calls.values()
                         if state.device_before_share is not None), None)
        for state in self.calls.values():
            state.device_before_share = None
            state.awaiting_share = False
        device = previous or self.last_camera or 'system_default'
        BlinkLogger().log_info('[screen-request] screen sharing stopped from the system, video back to %s' % device)
        self.select_device(device)

    def _NH_SIPApplicationWillEnd(self, sender, data):
        # Quitting while sharing: the screen is not the device next time
        settings = SIPSimpleSettings()
        if not ScreenPointer.is_screen_device(settings.video.device):
            return
        previous = next((state.device_before_share for state in self.calls.values()
                         if state.device_before_share is not None), None) or self.last_camera
        if previous is not None:
            BlinkLogger().log_info('[screen-request] quitting while sharing, video device back to %s' % previous)
            self._capture_resolution_for(previous, settings)
            settings.video.device = previous
            settings.save()

    def _restore_device(self, state):
        previous, state.device_before_share = state.device_before_share, None
        state.awaiting_share = False
        if previous is None or self._anyone_sharing():
            return
        settings = SIPSimpleSettings()
        if not ScreenPointer.is_screen_device(settings.video.device):
            return      # already moved off the screen
        BlinkLogger().log_info('[screen-request] sharing over, video back to %s' % previous)
        self.select_device(previous)

    # --- drawing -----------------------------------------------------------------

    def _draw(self, x, y):
        index = _local_screen_index()
        if index is None:
            return
        screen = _screen_for_index(index)
        if screen is None:
            BlinkLogger().log_info('[pointer] no display for screen %d' % (index + 1))
            return
        frame_w, frame_h = -1, -1
        try:
            frame_w, frame_h = SIPApplication.video_device.producer.framesize
        except Exception:
            pass
        size = screen.frame().size
        point = ScreenPointer.frame_to_screen(x, y, frame_w, frame_h, size.width, size.height,
                                              _capture_letterboxes() and frame_w > 0 and frame_h > 0)
        if point is None:
            return      # on the letterbox bars
        if self.overlay is None:
            self.overlay = PointerOverlay()
        self.overlay.show(screen, point[0], point[1])
