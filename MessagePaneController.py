# Copyright (C) 2009-2026 AG Projects. See LICENSE for details.
#

"""The messages view beside the contact list in the main window.

A split view, not the audio drawer: an NSDrawer is capped at the width of
the window it hangs off, so a wide transcript dragged the contact list wide
with it and could not be dragged wider than the list. In a split view the
transcript takes whatever width it is given and the list stays narrow.
This controller owns the messages side and implements the host protocol from
MessageHost.py, so SMSWindowManagerClass can hand it conversations exactly as
it hands them to the legacy tabbed SMSWindowController.

The view is built in code rather than loaded from a nib: it is a header, a
container and a label, and every outlet is one more thing to mis-wire.

Conversations are added but not created here -- nothing arriving over the
wire builds a conversation any more. The user clicks a contact, that creates
the viewer, and it lands here.
"""

from AppKit import (NSRoundedBezelStyle,
                    NSAlert,
                    NSAlertFirstButtonReturn,
                    NSApp,
                    NSAttributedString,
                    NSBezierPath,
                    NSBox,
                    NSDragOperationCopy,
                    NSDragOperationNone,
                    NSFilenamesPboardType,
                    NSButton,
                    NSCenterTextAlignment,
                    NSColor,
                    NSCursor,
                    NSFont,
                    NSFontAttributeName,
                    NSForegroundColorAttributeName,
                    NSImage,
                    NSImageOnly,
                    NSNoImage,
                    NSLineBreakByTruncatingTail,
                    NSLineBreakByTruncatingMiddle,
                    NSBezelBorder,
                    NSMenu,
                    NSMenuItem,
                    NSPasteboard,
                    NSScrollView,
                    NSStringPboardType,
                    NSTextView,
                    NSSplitView,
                    NSSplitViewDividerStyleThin,
                    NSTextField,
                    NSView,
                    NSViewHeightSizable,
                    NSViewMaxYMargin,
                    NSViewMinXMargin,
                    NSViewMinYMargin,
                    NSViewMaxXMargin,
                    NSSegmentedControl,
                    NSViewWidthSizable)
from Foundation import (NSArray,
                        NSLocalizedString,
                        NSMakeRect,
                        NSMakeSize,
                        NSObject,
                        NSPoint)

import os

import objc

from application.notification import NotificationCenter, IObserver
from application.python import Null
from sipsimple.account import BonjourAccount
from MediaStream import (STATE_DNS_LOOKUP, STATE_CONNECTING, STATE_CONNECTED,
                         STREAM_WAITING_DNS_LOOKUP, STREAM_RINGING, STREAM_CONNECTING,
                         STREAM_PROPOSING, STREAM_CONNECTED, STREAM_INCOMING)
from zope.interface import implementer

from BlinkLogger import BlinkLogger
from Avatars import AvatarView, avatar_image
from util import (otr_enabled_for_account, pgp_enabled_for_account,
                  run_in_gui_thread)
from MessageBubbleView import (transcript_font_size, set_transcript_font_size,
                               FONT_SIZE_STEP, MIN_BODY_FONT_SIZE,
                               MAX_BODY_FONT_SIZE, PlaybackStopButton)
from PlaybackMonitor import PLAYBACK_STATE_CHANGED, playback_monitor


HEADER_HEIGHT = 44.0
AVATAR_SIZE = 28.0
# The contact's avatar drawn in place of the application icon on the PGP
# key panel, at the size an alert draws its icon.
PANEL_AVATAR_SIZE = 64.0
LOCK_SIZE = 14.0
# The lock is a badge on the avatar's bottom left corner, sticking out past it
# by LOCK_BADGE_OFFSET, as on Blink Qt: a round chip with the lock inside.
LOCK_BADGE = 16.0
LOCK_BADGE_IMAGE = 10.0
LOCK_BADGE_OFFSET = 4.0
# Segmented pairs in the header (A- A+, audio | video), as on Blink Qt.
# Wide enough for "A\u2212" at the small control size with the segment's own
# inset; narrower and AppKit truncates the label to an ellipsis.
SEGMENT_W = 34.0
SEGMENT_H = 22.0
NSSegmentStyleRoundRect = 3
NSSegmentSwitchTrackingMomentary = 2
NSSegmentSwitchTrackingSelectAny = 1
NSSmallControlSize = 1
# Drawn if the lock artwork cannot be loaded: the control has to keep its
# place in the header whatever happens to the image files.
LOCK_GLYPH = chr(128274)
PAD = 8.0
# Safari's text-size pair: a small A and a big A, sitting beside the lock.
FONT_BUTTON_W = 20.0
FONT_BUTTON_H = 20.0
FONT_BUTTON_SMALL = 10.0
FONT_BUTTON_LARGE = 15.0
# The history navigator: a calendar that drills year -> month -> day.
HISTORY_BUTTON_W = 22.0
HISTORY_GLYPH = chr(128197)
# Location, immediately left of the calendar: a pin, which is the glyph the
# map bubbles and the system notes already use for this ("\U0001F4CD started
# sharing live location"), so the button and what it produces are visibly
# the same feature.
LOCATION_BUTTON_W = 22.0
LOCATION_GLYPH = chr(128205)
# Calling, immediately left of the pin: the same handset the rest of the
# application uses for an audio session, so the button says what it starts
# without a label.
#
# Drawn a couple of points smaller than its neighbours so it does not LOOK
# bigger than them. Emoji share an em box but not how much of it they ink:
# the pin and the calendar leave air around themselves, the handset fills
# its box corner to corner. Matched by point size they come out visibly
# uneven, so what is matched here is the drawn glyph instead. One constant,
# because it is a thing to nudge by eye.
CALL_BUTTON_W = 22.0
CALL_GLYPH = chr(128222)
CALL_GLYPH_SIZE = FONT_BUTTON_LARGE - 4.0
# Video, immediately left of the handset: the same camera artwork as the
# video segment at the bottom of the contacts window, so the two controls
# that start a video call look like one. The artwork is large; it is drawn
# at a size matched by eye to the glyphs beside it. The glyph is only the
# fallback for a bundle without the image.
VIDEO_BUTTON_W = 22.0
VIDEO_IMAGE_NAME = 'video'
VIDEO_IMAGE_SIZE = 16.0
VIDEO_GLYPH = chr(128249)
VIDEO_GLYPH_SIZE = CALL_GLYPH_SIZE
# Stop whatever is playing, immediately left of the camera. Only there
# while something IS playing: one player serves the whole application, and
# once the user has clicked another contact the bubble that started the
# clip is no longer on screen to stop it. This is the control that is.
#
# Drawn as the play key rather than as a glyph like its neighbours: it is
# the same transport, and the row it sits in is the only place the user
# can reach it once the bubble has gone. A disc wants a little more room
# than a text glyph does.
STOP_BUTTON_W = 20.0
# The local account this conversation sends from: a pill on the info line,
# right after the address. A pill rather than a plain run of text because
# it is also the control that changes the account -- it is the only part
# of that line that is a choice, and looking like a control is what says
# so. Shown only where there is more than one account to choose between.
ACCOUNT_PILL_FONT_SIZE = 10.0
ACCOUNT_PILL_H = 15.0
# Left and right air inside the pill, and the gap between the address and
# the pill that follows it.
ACCOUNT_PILL_PAD = 7.0
ACCOUNT_PILL_GAP = 6.0
# What the account pill is left when the address would otherwise take the
# whole line. Enough to read "From a@b" as a pill rather than as an
# ellipsis; the address gives way first because it is the half that
# truncates gracefully.
ACCOUNT_PILL_MIN_W = 76.0
TARGET_CHEVRON = chr(0x25BE)
MONTH_NAMES = ('January', 'February', 'March', 'April', 'May', 'June', 'July',
               'August', 'September', 'October', 'November', 'December')


# The contact list never goes below this, and the transcript never below
# its own minimum -- between them they are what makes the divider stop in
# sensible places instead of letting either side vanish.
LIST_MIN_WIDTH = 274.0
PANE_MIN_WIDTH = 320.0


def show_public_key_panel(key_text, key_id, name, avatar=None):
    """A peer's public key, to look at and to copy.

    The same panel Sylk Mobile has: the key ID large enough to read out
    loud, the armoured key underneath, and a Copy button -- comparing the
    ID against the other device is what makes the key worth anything, and
    that is done out of band, by a human. Shared by the message pane's
    encryption menu and the Edit Contact panel, so a key looks the same
    wherever it is opened from.
    """
    if not key_text:
        return
    copied = False
    while True:
        alert = NSAlert.alloc().init()
        alert.setMessageText_(
            NSLocalizedString("PGP key ID %s", "Window title") % (key_id or '?'))
        alert.setInformativeText_(
            NSLocalizedString("Copied to the clipboard.", "Label") if copied else
            NSLocalizedString("The public key of %s. The key ID above is the one "
                              "the other device shows for the same key: if they "
                              "match, it is the same key.", "Label") % name)

        frame = NSMakeRect(0, 0, 460, 240)
        text = NSTextView.alloc().initWithFrame_(frame)
        text.setEditable_(False)
        text.setSelectable_(True)
        text.setVerticallyResizable_(True)
        text.setHorizontallyResizable_(False)
        text.setAutoresizingMask_(NSViewWidthSizable)
        text.setFont_(NSFont.userFixedPitchFontOfSize_(10.0))
        text.setString_(key_text)

        scroll = NSScrollView.alloc().initWithFrame_(frame)
        scroll.setHasVerticalScroller_(True)
        scroll.setBorderType_(NSBezelBorder)
        scroll.setDocumentView_(text)
        alert.setAccessoryView_(scroll)

        if avatar is not None:
            alert.setIcon_(avatar)

        alert.addButtonWithTitle_(NSLocalizedString("Copy", "Button title"))
        alert.addButtonWithTitle_(NSLocalizedString("Close", "Button title"))
        try:
            response = alert.runModal()
        except Exception as e:
            BlinkLogger().log_error('Cannot show the public key of %s: %s' % (name, e))
            return
        if response != NSAlertFirstButtonReturn:
            return
        # Copy leaves the panel open -- the key ID is what the user is here
        # to read, and closing it the moment they copy the key would take it
        # away mid-comparison.
        try:
            board = NSPasteboard.generalPasteboard()
            board.declareTypes_owner_(
                NSArray.arrayWithObject_(NSStringPboardType), None)
            board.setString_forType_(key_text, NSStringPboardType)
            copied = True
        except Exception as e:
            BlinkLogger().log_error('Cannot copy the public key: %s' % e)
            return


class AddressLabel(NSTextField):
    """The peer's address in the header, clickable when there is a choice.

    A plain label for a contact with one address. For a contact with more
    than one it says which address the conversation is sending to, and a
    click on it offers the others -- the same place, and the same kind of
    menu, as the account pill beside it offers the sending side.
    """

    def initWithFrame_(self, frame):
        self = objc.super(AddressLabel, self).initWithFrame_(frame)
        if self:
            self._onClick = None
        return self

    @objc.python_method
    def setClickHandler(self, handler):
        # ==, not is: a bound method is a new object on every access.
        if handler == self._onClick:
            return
        self._onClick = handler
        window = self.window()
        if window is not None:
            window.invalidateCursorRectsForView_(self)

    def resetCursorRects(self):
        if self._onClick is not None:
            self.addCursorRect_cursor_(self.bounds(), NSCursor.pointingHandCursor())

    def mouseDown_(self, event):
        if self._onClick is None:
            objc.super(AddressLabel, self).mouseDown_(event)
            return
        self._onClick(self)


class AccountPill(NSButton):
    """The account name, drawn in a rounded capsule.

    A button with the border turned off and the capsule drawn by hand:
    a bordered NSButton at this size is a chunky push button that would
    outweigh the name above it, and a borderless one is indistinguishable
    from the address beside it. The capsule is the middle: quiet enough
    for a second line, obviously a thing to click.
    """

    def drawRect_(self, rect):
        bounds = self.bounds()
        radius = bounds.size.height / 2.0
        capsule = NSMakeRect(0.5, 0.5, bounds.size.width - 1.0, bounds.size.height - 1.0)
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(capsule, radius, radius)
        # Pressed reads as a darker fill rather than a different shape, so
        # the line does not jump while the menu is coming up.
        try:
            pressed = bool(self.cell().isHighlighted())
        except Exception:
            pressed = False
        (NSColor.tertiaryLabelColor() if pressed else NSColor.quaternaryLabelColor()).setFill()
        path.fill()
        objc.super(AccountPill, self).drawRect_(rect)


class MessageHeaderView(NSView):
    """The header strip, which re-lays its text when the pane is resized.

    The buttons are pinned to the right edge by their autoresizing masks
    and need no help. The address and the account pill are placed against
    each other from the left, so how much room they have is a question
    only the header can answer, and only once it knows its new width.
    """

    controller = None

    def resizeSubviewsWithOldSize_(self, oldSize):
        objc.super(MessageHeaderView, self).resizeSubviewsWithOldSize_(oldSize)
        controller = self.controller
        if controller is None or getattr(controller, 'accountPill', None) is None:
            return                      # still being built
        try:
            controller._setInfoLine(controller._selected)
        except Exception as e:
            BlinkLogger().log_error('Cannot lay out the header: %s' % e)


class MessagePaneSplitView(NSSplitView):
    """Contact list on the left, conversation on the right.

    Its own delegate, so the geometry rules live with the view instead of
    being spread across the window controller. The rule is deliberately not
    the proportional one NSSplitView does by default: the contact list keeps
    the width the user gave it and the transcript absorbs every change,
    which is what makes the window behave like a chat client rather than a
    pair of panes fighting over a percentage.
    """

    def initWithFrame_(self, frame):
        self = objc.super(MessagePaneSplitView, self).initWithFrame_(frame)
        if self:
            self.setVertical_(True)
            self.setDividerStyle_(NSSplitViewDividerStyleThin)
            self.setDelegate_(self)
        return self

    @objc.python_method
    def _bounds(self):
        size = self.frame().size
        return size, max(size.width - self.dividerThickness(), 0.0)

    @objc.python_method
    def _clampListWidth(self, width, room):
        upper = max(LIST_MIN_WIDTH, room - PANE_MIN_WIDTH)
        return min(max(width, LIST_MIN_WIDTH), upper)

    def splitView_constrainMinCoordinate_ofSubviewAt_(self, splitView, proposed, index):
        return max(proposed, LIST_MIN_WIDTH)

    def splitView_constrainMaxCoordinate_ofSubviewAt_(self, splitView, proposed, index):
        size, room = self._bounds()
        return min(proposed, max(LIST_MIN_WIDTH, room - PANE_MIN_WIDTH))

    def splitView_constrainSplitPosition_ofSubviewAt_(self, splitView, proposed, index):
        size, room = self._bounds()
        return self._clampListWidth(proposed, room)

    def splitView_resizeSubviewsWithOldSize_(self, splitView, oldSize):
        views = self.subviews()
        if views.count() < 2:
            self.adjustSubviews()
            return
        left = views.objectAtIndex_(0)
        right = views.objectAtIndex_(1)
        size, room = self._bounds()
        list_width = self._clampListWidth(left.frame().size.width, room)
        left.setFrame_(NSMakeRect(0, 0, list_width, size.height))
        right.setFrame_(NSMakeRect(list_width + self.dividerThickness(), 0,
                                   max(room - list_width, 0.0), size.height))

    @objc.python_method
    def listWidth(self):
        views = self.subviews()
        if views.count() < 1:
            return LIST_MIN_WIDTH
        return views.objectAtIndex_(0).frame().size.width

    @objc.python_method
    def setListWidth(self, width):
        size, room = self._bounds()
        self.setPosition_ofDividerAtIndex_(self._clampListWidth(width, room), 0)


class MessageDropView(NSView):
    """The conversation area, as somewhere to drop files on.

    Registered on the container rather than on the transcript inside it:
    neither the scroll view nor the message list registers for dragged
    types, so a drop anywhere over the conversation walks up to this one
    view -- which is what makes the whole pane the target rather than a
    strip of it.
    """

    controller = None

    def initWithFrame_(self, frame):
        self = objc.super(MessageDropView, self).initWithFrame_(frame)
        if self:
            self.registerForDraggedTypes_(
                NSArray.arrayWithObject_(NSFilenamesPboardType))
        return self

    @objc.python_method
    def _files(self, sender):
        board = sender.draggingPasteboard()
        if not board.types().containsObject_(NSFilenamesPboardType):
            return None
        names = board.propertyListForType_(NSFilenamesPboardType)
        files = [str(name) for name in names or [] if os.path.isfile(str(name))]
        return files or None

    @objc.python_method
    def _isRoundTrip(self, sender):
        """Whether this drag started in the conversation it is over.

        A file dragged out of a bubble and let go over the same transcript
        is somebody changing their mind, not somebody sending the file to
        the person who just sent it to them. Without this it lands as a
        second, identical transfer.

        Dropping it on a DIFFERENT conversation is a real thing to want --
        that is forwarding -- so only the round trip is refused.
        """
        if self.controller is None:
            return False
        try:
            return self.controller.dragCameFromSelectedConversation(
                sender.draggingSource())
        except Exception:
            return False

    def draggingEntered_(self, sender):
        if self.controller is None or not self.controller.canReceiveDroppedFiles():
            return NSDragOperationNone
        if self._isRoundTrip(sender):
            # Refused at the door, so the pointer shows the no-entry cursor
            # and the file springs back rather than appearing to be
            # accepted and then silently doing nothing.
            return NSDragOperationNone
        return NSDragOperationCopy if self._files(sender) else NSDragOperationNone

    def prepareForDragOperation_(self, sender):
        return bool(self._files(sender)) and not self._isRoundTrip(sender)

    def performDragOperation_(self, sender):
        files = self._files(sender)
        if not files or self.controller is None or self._isRoundTrip(sender):
            return False
        return self.controller.sendFiles(files)


@implementer(IObserver)
class MessagePaneController(NSObject):

    def initWithOwner_(self, owner):
        self = objc.super(MessagePaneController, self).init()
        if self:
            self._owner = owner            # ContactWindowController
            self._viewers = []
            self._content_views = {}       # viewer -> its content view
            self._selected = None
            self._unread = {}
            self._buildView()
            # A contact's name and icon are read once, when its conversation
            # is opened. Editing the contact afterwards has to reach the
            # header, or the pane goes on calling someone by the name they
            # were just renamed away from.
            try:
                NotificationCenter().add_observer(self, name='BlinkContactsHaveChanged')
                # The pin's visibility depends on a setting the SERVER
                # fills in: sms.history_url arrives in a message after
                # registration, which can easily be after the user has
                # already clicked a contact. Without this the pin would
                # stay hidden until they clicked away and back.
                NotificationCenter().add_observer(self, name='CFGSettingsObjectDidChange')
                # The lock in the header is read off the conversation, and
                # the conversation learns what it is worth after it has been
                # selected: the private key and the peer's public key are
                # loaded when the viewer is built, PGP keys arrive per
                # account after registration, and OTR is negotiated later
                # still. Without these the header kept whatever the lock
                # happened to be at selection time -- typically grey, and
                # grey it stayed for the rest of the session.
                for name in ('ChatStreamOTREncryptionStateChanged',
                             'OTREncryptionDidStop',
                             'PGPEncryptionStateChanged',
                             'PGPPublicKeyReceived',
                             'BlinkConversationAccountChanged',
                             'BlinkConversationTargetChanged'):
                    NotificationCenter().add_observer(self, name=name)
                # The stop button belongs to the pane rather than to the
                # conversation that started the clip, so it has to hear
                # about playback that began -- and ended -- somewhere else.
                NotificationCenter().add_observer(
                    self, name=PLAYBACK_STATE_CHANGED)
                # The audio | video segments follow a call to the
                # conversation's party (updateCallSegmentState).
                for name in ('BlinkSessionChangedState', 'BlinkStreamHandlersChanged',
                             'BlinkStreamHandlerChangedState',
                             'BlinkSessionDidStart', 'BlinkSessionDidEnd', 'BlinkSessionDidFail'):
                    NotificationCenter().add_observer(self, name=name)
            except Exception as e:
                # Worth surviving: without the pane there is no messages UI
                # at all, and the app quietly falls back to the old tabbed
                # window -- a much bigger loss than a stale header name.
                BlinkLogger().log_error('Cannot watch for contact changes: %s' % e)
        return self

    @objc.python_method
    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification.sender, notification.data)

    @objc.python_method
    def _NH_BlinkSessionChangedState(self, sender, data):
        if self._selected is not None:
            self.updateCallSegmentState()

    _NH_BlinkStreamHandlersChanged = _NH_BlinkSessionChangedState
    _NH_BlinkStreamHandlerChangedState = _NH_BlinkSessionChangedState
    _NH_BlinkSessionDidStart = _NH_BlinkSessionChangedState
    _NH_BlinkSessionDidEnd = _NH_BlinkSessionChangedState
    _NH_BlinkSessionDidFail = _NH_BlinkSessionChangedState

    @objc.python_method
    def _NH_BlinkContactsHaveChanged(self, sender, data):
        self.refreshContactDetails()

    @objc.python_method
    def _NH_CFGSettingsObjectDidChange(self, sender, data):
        # Fires for every setting in the application; only one of them
        # changes anything here, so it is checked before doing any work.
        try:
            modified = data.modified
        except AttributeError:
            return
        if 'sms.history_url' in modified:
            self.updateLocationButton(self._selected)
        # Switching OTR or PGP off for an account takes their items out of
        # the menu, and switching both off takes the lock away entirely --
        # while the conversation they belong to is on screen.
        if ('sms.enable_pgp' in modified or 'sms.enable_otr' in modified
                or 'chat.enable_encryption' in modified):
            self.updateEncryptionWidgets()

    # Encryption can change under a conversation at any time -- and it
    # changes for every conversation, not only the one on screen, so what
    # matters here is not which viewer the notification came from but that
    # the selected one is asked again. updateEncryptionWidgets reads the
    # state off the viewer, so re-reading after somebody else's change
    # costs a lock image and cannot show the wrong session's state.

    @objc.python_method
    def _NH_ChatStreamOTREncryptionStateChanged(self, sender, data):
        self.updateEncryptionWidgets()

    @objc.python_method
    def _NH_OTREncryptionDidStop(self, sender, data):
        self.updateEncryptionWidgets()

    @objc.python_method
    def _NH_PGPEncryptionStateChanged(self, sender, data):
        self.updateEncryptionWidgets()

    @objc.python_method
    def _NH_BlinkConversationAccountChanged(self, sender, data):
        """A conversation moved to another account.

        Not always the user's doing: a message arriving on a different
        account moves the conversation onto it, and the pill has to say
        so without anybody clicking anything.
        """
        if sender is not self._selected:
            return
        self._setInfoLine(sender)
        self.updateEncryptionWidgets(sender)
        self.updateLocationButton(sender)

    @objc.python_method
    def _NH_BlinkConversationTargetChanged(self, sender, data):
        """A conversation moved to another address of the same contact: picked
        in the header, or the contact wrote from it."""
        if sender is not self._selected:
            return
        self._setInfoLine(sender)
        self.updateEncryptionWidgets(sender)
        self.updateLocationButton(sender)

    @objc.python_method
    def _NH_PGPPublicKeyReceived(self, sender, data):
        # Posted per account: the key that just arrived may be the one the
        # conversation on screen was waiting for.
        self.updateEncryptionWidgets()

    @objc.python_method
    def _NH_BlinkPlaybackStateChanged(self, sender, data):
        self.updateStopPlaybackButton()

    # -- view ------------------------------------------------------------

    @objc.python_method
    def _buildView(self):
        self.view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 480, 395))
        self.view.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)

        header = MessageHeaderView.alloc().initWithFrame_(
            NSMakeRect(0, 395 - HEADER_HEIGHT, 480, HEADER_HEIGHT))
        header.setAutoresizingMask_(NSViewWidthSizable | NSViewMinYMargin)
        header.controller = self
        self.headerView = header

        self.avatarView = AvatarView.alloc().initWithFrame_(
            NSMakeRect(PAD, (HEADER_HEIGHT - AVATAR_SIZE) / 2.0, AVATAR_SIZE, AVATAR_SIZE))
        # The face is the way to the person. It is the one thing in this
        # strip that is entirely about WHO the conversation is with, so it
        # is where a click asking to change what is known about them
        # belongs -- the place every other client puts it.
        self.avatarView.setClickHandler(
            self.editPeerContact, NSLocalizedString("Edit this contact", "Tooltip"))
        header.addSubview_(self.avatarView)

        text_x = PAD + AVATAR_SIZE + PAD
        self.nameLabel = self._label(NSMakeRect(text_x, HEADER_HEIGHT / 2.0, 300, 17),
                                     NSFont.boldSystemFontOfSize_(13), NSColor.labelColor())
        self.nameLabel.setAutoresizingMask_(NSViewWidthSizable)
        header.addSubview_(self.nameLabel)

        self.infoLabel = self._label(NSMakeRect(text_x, HEADER_HEIGHT / 2.0 - 16, 300, 14),
                                     NSFont.systemFontOfSize_(11), NSColor.secondaryLabelColor(),
                                     cls=AddressLabel)
        # Truncated in the MIDDLE, unlike the name above it. This line is an
        # address, and for a Bonjour neighbour an instance id and the
        # computer it runs on -- both ends carry the information and the
        # middle of a uuid carries none, so a tail ellipsis would drop the
        # only human-readable half.
        self.infoLabel.cell().setLineBreakMode_(NSLineBreakByTruncatingMiddle)
        # Sized to its text rather than stretched, because the account pill
        # is placed immediately after it and has to know where it ends.
        header.addSubview_(self.infoLabel)

        self.accountPill = AccountPill.alloc().initWithFrame_(
            NSMakeRect(text_x, HEADER_HEIGHT / 2.0 - 16, 0, ACCOUNT_PILL_H))
        self.accountPill.setBordered_(False)
        self.accountPill.setTarget_(self)
        self.accountPill.setAction_('showAccountMenu:')
        self.accountPill.setHidden_(True)
        header.addSubview_(self.accountPill)

        avatar_frame = self.avatarView.frame()
        self.encryptionButton = NSButton.alloc().initWithFrame_(
            NSMakeRect(avatar_frame.origin.x - LOCK_BADGE_OFFSET, avatar_frame.origin.y - LOCK_BADGE_OFFSET,
                       LOCK_BADGE, LOCK_BADGE))
        self.encryptionButton.setAutoresizingMask_(NSViewMaxXMargin | NSViewMinYMargin)
        self.encryptionButton.setBezelStyle_(NSRoundedBezelStyle)
        self.encryptionButton.setBordered_(False)
        self.encryptionButton.setWantsLayer_(True)
        self.encryptionButton.layer().setCornerRadius_(LOCK_BADGE / 2.0)
        self.encryptionButton.layer().setBorderWidth_(1.0)
        self.encryptionButton.setImagePosition_(NSImageOnly)
        self.encryptionButton.setTitle_('')
        self.encryptionButton.setToolTip_(
            NSLocalizedString("Encryption", "Tooltip"))
        self.encryptionButton.setTarget_(self)
        self.encryptionButton.setAction_('showEncryptionMenu:')
        header.addSubview_(self.encryptionButton)
        # Draw it grey straight away: the header is built before anything is
        # selected, and a button with no image at all is an invisible one.
        self.updateEncryptionWidgets(None)

        # Right to left, as on Blink Qt: audio | video, the pin, A- | A+, and
        # the stop square. The calendar is not here: it sits left of the
        # transcript's search field (placeHistoryButton). The lock is a badge
        # on the avatar.
        button_y = (HEADER_HEIGHT - FONT_BUTTON_H) / 2.0
        stop_x = 480 - PAD - STOP_BUTTON_W

        # Text size: two segments rather than a menu -- making the transcript
        # readable is a thing people do while reading it.
        self.fontSegment = self._segmentedPair(
            ('A\u2212', 'A+'),
            (NSLocalizedString("Smaller text", "Tooltip"), NSLocalizedString("Larger text", "Tooltip")),
            'fontSegmentClicked:')
        header.addSubview_(self.fontSegment)
        self._updateFontButtons()

        self.historyButton = self._fontButton(
            NSMakeRect(0, 0, HISTORY_BUTTON_W, FONT_BUTTON_H),
            FONT_BUTTON_LARGE - 2.0, 'showHistoryDates:',
            NSLocalizedString("Jump to a date in this conversation", "Tooltip"),
            title=HISTORY_GLYPH)
        self.historyButton.setHidden_(True)

        self.locationButton = self._fontButton(
            NSMakeRect(0, button_y, LOCATION_BUTTON_W, FONT_BUTTON_H),
            FONT_BUTTON_LARGE - 2.0, 'showLocationMenu:',
            NSLocalizedString("Location", "Tooltip"),
            title=LOCATION_GLYPH)
        # Hidden until a conversation is selected and its account turns out
        # to be talking to a SylkServer. Starting visible would mean the pin
        # flickering in and out on the first click of a contact.
        self.locationButton.setHidden_(True)
        header.addSubview_(self.locationButton)

        # Audio | video as one control. The handset is the glyph the rest of
        # the application uses for an audio session; the camera is the
        # artwork of the video segment at the bottom of the contacts window.
        self.callSegment = self._segmentedPair(
            (CALL_GLYPH, VIDEO_GLYPH),
            (NSLocalizedString("Start an audio call", "Tooltip"), NSLocalizedString("Start a video call", "Tooltip")),
            'callSegmentClicked:')
        # A copy: imageNamed_ hands out the shared instance, and resizing
        # it would shrink the camera in the contacts window as well.
        camera = NSImage.imageNamed_(VIDEO_IMAGE_NAME)
        if camera is not None:
            camera = camera.copy()
            camera.setSize_(NSMakeSize(VIDEO_IMAGE_SIZE, VIDEO_IMAGE_SIZE))
            self.callSegment.setLabel_forSegment_('', 1)
            self.callSegment.setImage_forSegment_(camera, 1)
        # Pressed while a call to the conversation's party has audio, video
        # (updateCallSegmentState), so not momentary like A- A+.
        self.callSegment.cell().setTrackingMode_(NSSegmentSwitchTrackingSelectAny)
        # Hidden until there is somebody to call: a control that does nothing
        # is worse than no control.
        self.callSegment.setHidden_(True)
        header.addSubview_(self.callSegment)

        self.stopPlaybackButton = PlaybackStopButton.alloc().initWithFrame_(
            NSMakeRect(stop_x, button_y, STOP_BUTTON_W, FONT_BUTTON_H))
        self.stopPlaybackButton.setAutoresizingMask_(
            NSViewMinXMargin | NSViewMinYMargin)
        self.stopPlaybackButton.setToolTip_(
            NSLocalizedString("Stop playing", "Tooltip"))
        self.stopPlaybackButton.setTarget_(self)
        self.stopPlaybackButton.setAction_('stopPlayback:')
        # Only while a clip is playing. Leaving it there greyed out would
        # put a permanent dead button in a row whose other buttons all come
        # and go with what they act on.
        self.stopPlaybackButton.setHidden_(True)
        header.addSubview_(self.stopPlaybackButton)

        # Everything above was framed against a 480pt header; the row is
        # packed for real now that every button in it exists.
        self._layoutHeaderButtons()

        separator = NSBox.alloc().initWithFrame_(NSMakeRect(0, 395 - HEADER_HEIGHT - 1, 480, 1))
        separator.setBoxType_(2)           # NSBoxSeparator
        separator.setAutoresizingMask_(NSViewWidthSizable | NSViewMinYMargin)

        container = MessageDropView.alloc().initWithFrame_(NSMakeRect(0, 0, 480, 395 - HEADER_HEIGHT - 1))
        container.controller = self
        container.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        self.conversationContainer = container

        self.emptyLabel = self._label(NSMakeRect(0, container.frame().size.height / 2.0 - 10, 480, 20),
                                      NSFont.systemFontOfSize_(13), NSColor.secondaryLabelColor())
        self.emptyLabel.setAlignment_(NSCenterTextAlignment)
        self.emptyLabel.setAutoresizingMask_(NSViewWidthSizable | NSViewMinYMargin | NSViewMaxYMargin)
        self.emptyLabel.setStringValue_(NSLocalizedString("Select a contact to see messages", "Label"))
        container.addSubview_(self.emptyLabel)

        self.view.addSubview_(container)
        self.view.addSubview_(separator)
        self.view.addSubview_(header)

    # The header buttons, right to left, with the gap each one keeps from
    # its neighbour on the right. Laid out in code rather than left at
    # fixed frames because most of them come and go -- the lock with the
    # account's encryption settings, the pin with the server, the handset
    # with the conversation -- and a hidden button left holding its slot is
    # a hole in the row.
    HEADER_BUTTONS = (('callSegment', None, 0.0),
                      ('locationButton', 'LOCATION_BUTTON_W', 8.0),
                      ('fontSegment', None, 8.0),
                      ('stopPlaybackButton', 'STOP_BUTTON_W', 8.0))

    @objc.python_method
    def _layoutHeaderButtons(self):
        """Pack the visible header buttons against the right edge."""
        header = getattr(self, 'headerView', None)
        if header is None:
            return
        sizes = globals()
        x = header.frame().size.width - PAD
        placed = False
        for attribute, width_name, gap in self.HEADER_BUTTONS:
            button = getattr(self, attribute, None)
            if button is None:
                continue                # not built yet
            if button.isHidden():
                continue
            if width_name is None:      # a segmented pair: its own size
                width, height = button.frame().size.width, button.frame().size.height
            else:
                width, height = sizes[width_name], FONT_BUTTON_H
            y = (HEADER_HEIGHT - height) / 2.0
            x -= (gap if placed else 0.0) + width
            button.setFrame_(NSMakeRect(x, y, width, height))
            placed = True

    @objc.python_method
    def _fontButton(self, frame, size, action, tooltip, title='A'):
        button = NSButton.alloc().initWithFrame_(frame)
        button.setAutoresizingMask_(NSViewMinXMargin | NSViewMinYMargin)
        button.setBordered_(False)
        button.setAttributedTitle_(
            NSAttributedString.alloc().initWithString_attributes_(
                title, {NSFontAttributeName: NSFont.systemFontOfSize_(size),
                        NSForegroundColorAttributeName: NSColor.secondaryLabelColor()}))
        button.setToolTip_(tooltip)
        button.setTarget_(self)
        button.setAction_(action)
        return button

    @objc.python_method
    def _segmentedPair(self, labels, tooltips, action):
        """Two momentary segments as one control (A- A+, audio | video), as on Blink Qt."""
        control = NSSegmentedControl.alloc().initWithFrame_(NSMakeRect(0, 0, 2 * SEGMENT_W, SEGMENT_H))
        control.setSegmentCount_(2)
        control.setSegmentStyle_(NSSegmentStyleRoundRect)
        control.cell().setTrackingMode_(NSSegmentSwitchTrackingMomentary)
        control.cell().setControlSize_(NSSmallControlSize)
        control.setFont_(NSFont.systemFontOfSize_(NSFont.smallSystemFontSize()))
        for index, (label, tooltip) in enumerate(zip(labels, tooltips)):
            control.setLabel_forSegment_(label, index)
            control.setWidth_forSegment_(SEGMENT_W, index)
            control.cell().setToolTip_forSegment_(tooltip, index)
        control.sizeToFit()
        control.setAutoresizingMask_(NSViewMinXMargin | NSViewMinYMargin)
        control.setTarget_(self)
        control.setAction_(action)
        return control

    @objc.IBAction
    def fontSegmentClicked_(self, sender):
        if sender.selectedSegment() == 0:
            self._stepFontSize(-FONT_SIZE_STEP)
        else:
            self._stepFontSize(FONT_SIZE_STEP)

    @objc.IBAction
    def callSegmentClicked_(self, sender):
        media_type = 'video' if sender.selectedSegment() == 1 else 'audio'
        controller = self._callSessionFor(self._selected)
        if controller is None:
            self._startCall(media_type)
        elif media_type == 'video' and not controller.hasStreamOfType('video') \
                and controller.state == STATE_CONNECTED and not getattr(controller, 'inProposal', False):
            BlinkLogger().log_info('Message pane: add video to the call with %s' % controller.remoteAOR)
            controller.addVideoToSession()
        # Audio starts no other call, and ending is the call's own Hang up:
        # the segments go back to what the call has
        self.updateCallSegmentState()

    # A call that is on: being set up or connected
    _CALL_ACTIVE_STATES = (STATE_DNS_LOOKUP, STATE_CONNECTING, STATE_CONNECTED)
    # ... and whose audio is: the session state alone lags behind the end of
    # a call (end() in DNS lookup never leaves it, a session that was never
    # started stays CONNECTING), which left the handset pressed and dead.
    _AUDIO_LIVE_STATES = (STREAM_WAITING_DNS_LOOKUP, STREAM_RINGING, STREAM_CONNECTING,
                          STREAM_PROPOSING, STREAM_CONNECTED, STREAM_INCOMING)

    @objc.python_method
    def _callSessionFor(self, viewer):
        """The call with audio to this conversation's party that is on, or None."""
        if viewer is None or self.isConferenceViewer(viewer):
            return None
        def aor(uri):
            text = str(uri or '').strip().lower()
            for prefix in ('sips:', 'sip:'):
                if text.startswith(prefix):
                    text = text[len(prefix):]
            return text.split(';', 1)[0]
        addresses = {aor(getattr(viewer, 'remote_uri', None)), aor(getattr(viewer, 'target_uri', None))}
        contact = getattr(viewer, 'contact', None)
        for entry in (getattr(contact, 'uris', None) or []):
            addresses.add(aor(getattr(entry, 'uri', entry)))
        addresses.discard('')
        account = getattr(viewer, 'account', None)
        try:
            from SessionController import SessionControllersManager
            controllers = list(SessionControllersManager().sessionControllers)
        except Exception:
            return None
        for controller in controllers:
            if controller.state not in self._CALL_ACTIVE_STATES:
                continue
            audio = controller.streamHandlerOfType('audio')
            if audio is None or getattr(audio, 'status', None) not in self._AUDIO_LIVE_STATES:
                continue
            if account is not None and controller.account is not account:
                continue
            if aor(controller.remoteAOR) in addresses:
                return controller
        return None

    @objc.python_method
    def updateCallSegmentState(self):
        """With a call to the conversation's party on, the segments show it: pressed
        while it has audio, video. Audio then starts no other call and Video adds
        video to it (only once connected, and not while a proposal is pending)."""
        control = getattr(self, 'callSegment', None)
        if control is None:
            return
        viewer = self._selected
        controller = self._callSessionFor(viewer)
        cell = control.cell()
        if controller is None:
            control.setSelected_forSegment_(False, 0)
            control.setSelected_forSegment_(False, 1)
            control.setEnabled_forSegment_(viewer is not None, 0)
            if not self.isConferenceViewer(viewer):
                cell.setToolTip_forSegment_(NSLocalizedString("Start an audio call", "Tooltip"), 0)
                cell.setToolTip_forSegment_(NSLocalizedString("Start a video call", "Tooltip"), 1)
                control.setEnabled_forSegment_(viewer is not None and self._videoSupported(), 1)
            return
        has_video = controller.hasStreamOfType('video')
        control.setSelected_forSegment_(True, 0)
        control.setSelected_forSegment_(has_video, 1)
        cell.setToolTip_forSegment_(
            NSLocalizedString("Connecting...", "Tooltip") if controller.state != STATE_CONNECTED else
            NSLocalizedString("Audio call in progress (Hang up ends it)", "Tooltip"), 0)
        if has_video:
            cell.setToolTip_forSegment_(NSLocalizedString("Video call in progress (Hang up ends it)", "Tooltip"), 1)
            control.setEnabled_forSegment_(True, 1)
        else:
            cell.setToolTip_forSegment_(NSLocalizedString("Add video to the call", "Tooltip"), 1)
            control.setEnabled_forSegment_(controller.state == STATE_CONNECTED and self._videoSupported()
                                           and not getattr(controller, 'inProposal', False), 1)

    @objc.python_method
    def _styleLockBadge(self):
        """The badge's chip: colours resolved now, as a layer does not follow the appearance."""
        try:
            layer = self.encryptionButton.layer()
            appearance = self.encryptionButton.effectiveAppearance()
            from AppKit import NSAppearance
            previous = NSAppearance.currentAppearance()
            NSAppearance.setCurrentAppearance_(appearance)
            try:
                layer.setBackgroundColor_(NSColor.controlBackgroundColor().CGColor())
                layer.setBorderColor_(NSColor.separatorColor().CGColor())
            finally:
                NSAppearance.setCurrentAppearance_(previous)
        except Exception as e:
            BlinkLogger().log_debug('Cannot style the lock badge: %s' % e)

    @objc.python_method
    def placeHistoryButton(self, viewer):
        """The calendar sits left of the search field of the conversation on screen, as on Blink Qt."""
        button = getattr(self, 'historyButton', None)
        if button is None:
            return
        controller = getattr(viewer, 'chatViewController', None) if viewer is not None else None
        attach = getattr(controller, 'setChromeAccessory', None)
        if attach is None:
            button.setHidden_(True)
            return
        try:
            attach(button)
        except Exception as e:
            BlinkLogger().log_error('Cannot place the calendar button: %s' % e)

    @objc.IBAction
    def increaseFontSize_(self, sender):
        self._stepFontSize(FONT_SIZE_STEP)

    @objc.IBAction
    def decreaseFontSize_(self, sender):
        self._stepFontSize(-FONT_SIZE_STEP)

    @objc.python_method
    def _stepFontSize(self, delta):
        """Resize the transcript, and every other one that is open.

        The size belongs to the reader rather than to the conversation, so
        the conversations not on screen are moved too -- otherwise clicking
        a different contact would undo what the user just did.
        """
        size = set_transcript_font_size(transcript_font_size() + delta)
        for viewer in list(self._viewers):
            controller = getattr(viewer, 'chatViewController', None)
            apply_size = getattr(controller, 'applyTranscriptFontSize', None)
            if apply_size is None:
                continue
            try:
                apply_size(size)
            except Exception as e:
                BlinkLogger().log_error('Cannot resize a transcript: %s' % e)
        self._updateFontButtons()

    @objc.python_method
    def _updateFontButtons(self):
        """Grey out whichever end of the range we have reached."""
        try:
            size = transcript_font_size()
            self.fontSegment.setEnabled_forSegment_(size > MIN_BODY_FONT_SIZE, 0)
            self.fontSegment.setEnabled_forSegment_(size < MAX_BODY_FONT_SIZE, 1)
        except Exception:
            pass

    # -- account -----------------------------------------------------------

    @objc.python_method
    def _switchableAccounts(self):
        """The accounts a conversation could be moved to.

        Enabled SIP accounts only. Bonjour is left out on purpose: a
        Bonjour conversation is addressed by instance id on the link local
        account and is not the same conversation over SIP, in either
        direction.
        """
        try:
            from sipsimple.account import AccountManager
            return [account for account in AccountManager().get_accounts()
                    if account is not BonjourAccount() and account.enabled]
        except Exception as e:
            BlinkLogger().log_error('Cannot read the account list: %s' % e)
            return []

    @objc.python_method
    def _accountPillApplies(self, viewer):
        """Whether this conversation gets an account pill at all.

        One account is nothing to choose between and a Bonjour
        conversation cannot be moved, so in both cases the pill would be a
        control that says something obvious and does nothing.
        """
        if viewer is None or getattr(viewer, 'account', None) is BonjourAccount():
            return False
        return len(self._switchableAccounts()) > 1

    @objc.python_method
    def _setInfoLine(self, viewer):
        """Write the second line of the header: address, dash, account pill.

        One method for both because they share a line and sit against each
        other: address at the left, then the pill immediately after it.

        The address is given its full width -- sizeToFit rather than a
        measured string, because an NSTextField insets its text inside its
        frame and a frame sized to the glyphs alone comes back with an
        ellipsis on an address that would have fitted.
        """
        from ContactMangler import mangled_text
        text = self._infoTextFor(viewer) if viewer is not None else ''
        # Display only: _infoTextFor is also the address the pane works
        # with, so the substitution happens here and goes no further.
        text = mangled_text(text, uri=str(getattr(viewer, 'remote_uri', '') or ''))
        # A contact with more than one address: the address is a menu, and
        # the chevron is what says so before anybody clicks.
        targets = self._targetChoices(viewer) if text else []
        if len(targets) > 1:
            text = '%s %s' % (text, TARGET_CHEVRON)
            self.infoLabel.setClickHandler(self.showTargetMenu_)
        else:
            self.infoLabel.setClickHandler(None)
        # The dash belongs to the pill, not to the address: it is there to
        # separate the two, and there is nothing to separate without it.
        if text and self._accountPillApplies(viewer):
            text = '%s -' % text
        self.infoLabel.setStringValue_(text)

        frame = self.infoLabel.frame()
        try:
            self.infoLabel.sizeToFit()
            width = self.infoLabel.frame().size.width
        except Exception:
            width = frame.size.width

        # Never past the buttons. sizeToFit asks the text how wide it would
        # LIKE to be, and for a Bonjour conversation that is an instance id
        # plus a computer name -- wider than the header -- so the label was
        # laid straight across the call, history, text-size and lock
        # buttons and drew its address behind them.
        room = max(0.0, self._headerContentRightEdge() - frame.origin.x)
        if self._accountPillApplies(viewer):
            # The pill sits after the address on the same line, so the room
            # it needs comes out of the address's share rather than being
            # taken from it afterwards.
            room = max(0.0, room - ACCOUNT_PILL_GAP - ACCOUNT_PILL_MIN_W)
        width = min(width, room)
        self.infoLabel.setFrame_(
            NSMakeRect(frame.origin.x, frame.origin.y, width, frame.size.height))
        # What was trimmed is still readable on hover.
        tooltip = text or None
        if len(targets) > 1:
            tooltip = NSLocalizedString("Messages are sent to %s. Click to send to another address of this contact.",
                                        "Tooltip") % mangled_text(str(getattr(viewer, 'remote_uri', '') or ''),
                                                                  uri=str(getattr(viewer, 'remote_uri', '') or ''))
        self.infoLabel.setToolTip_(tooltip)

        self._fitNameLabel()
        self.updateAccountPill(viewer)

    @objc.python_method
    def _fitNameLabel(self):
        """Stop the first line at the buttons too.

        It is width-sizable, so it grows with the pane and would otherwise
        run under them on a long name in a narrow window -- the same
        overlap the line below it had, one line up.
        """
        label = getattr(self, 'nameLabel', None)
        if label is None:
            return
        frame = label.frame()
        width = max(0.0, self._headerContentRightEdge() - frame.origin.x)
        if abs(width - frame.size.width) < 0.5:
            return
        label.setFrame_(
            NSMakeRect(frame.origin.x, frame.origin.y, width, frame.size.height))

    @objc.python_method
    def _headerContentRightEdge(self):
        """Where the header text has to stop: the leftmost visible button."""
        header = getattr(self, 'headerView', None)
        if header is None:
            return 480.0 - PAD
        edge = header.frame().size.width - PAD
        for attribute, _width, _gap in self.HEADER_BUTTONS:
            button = getattr(self, attribute, None)
            if button is None or button.isHidden():
                continue
            edge = min(edge, button.frame().origin.x)
        return edge - PAD

    @objc.python_method
    def updateAccountPill(self, viewer=None):
        """Name the account this conversation sends from, where it matters.

        One account is nothing to choose between and a Bonjour
        conversation cannot be moved at all, so in both cases the pill
        would be a control that says something obvious and does nothing.
        """
        viewer = viewer or self._selected
        show = self._accountPillApplies(viewer)

        self.accountPill.setHidden_(not show)
        if not show:
            return

        from ContactMangler import mangled_account_label
        account = mangled_account_label(str(viewer.account.id))
        # "From" inside the pill: on its own an address in a header is
        # read as the person being written to, which is precisely the
        # address sitting next to it. The word is what separates them.
        title = NSLocalizedString("From %s", "Label") % account
        font = NSFont.systemFontOfSize_(ACCOUNT_PILL_FONT_SIZE)
        self.accountPill.setAttributedTitle_(
            NSAttributedString.alloc().initWithString_attributes_(
                title, {NSFontAttributeName: font,
                        NSForegroundColorAttributeName: NSColor.secondaryLabelColor()}))
        self.accountPill.setToolTip_(
            NSLocalizedString("Messages are sent from %s. Click to send from another account.",
                              "Tooltip") % account)

        try:
            text_width = NSAttributedString.alloc().initWithString_attributes_(
                title, {NSFontAttributeName: font}).size().width
        except Exception:
            text_width = len(title) * ACCOUNT_PILL_FONT_SIZE * 0.6

        # Immediately after the address, not against the right edge: the
        # two are one statement about this conversation and belong
        # together. Only what is left before the buttons caps it, and only
        # in a pane too narrow to hold both.
        info = self.infoLabel.frame()
        x = info.origin.x + info.size.width + (ACCOUNT_PILL_GAP if info.size.width else 0.0)
        width = text_width + 2 * ACCOUNT_PILL_PAD
        room = max(0.0, self._headerContentRightEdge() - x)
        self.accountPill.setFrame_(
            NSMakeRect(x, info.origin.y - 1.0, min(width, room), ACCOUNT_PILL_H))

    @objc.IBAction
    def showAccountMenu_(self, sender):
        viewer = self._selected
        if viewer is None:
            return

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        title = menu.addItemWithTitle_action_keyEquivalent_(
            NSLocalizedString("Send messages from:", "Menu item"), None, '')
        title.setEnabled_(False)

        current = getattr(viewer, 'account', None)
        for account in self._switchableAccounts():
            item = menu.addItemWithTitle_action_keyEquivalent_(
                str(account.id), 'accountMenuAction:', '')
            item.setTarget_(self)
            item.setRepresentedObject_(str(account.id))
            item.setState_(1 if account is current else 0)
            # The account it already sends from stays in the list, ticked,
            # because that is what says which one it is -- but it is not
            # something to click.
            item.setEnabled_(account is not current)

        try:
            origin = NSPoint(0, sender.frame().size.height + 2.0)
            menu.popUpMenuPositioningItem_atLocation_inView_(None, origin, sender)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the account menu: %s' % e)

    @objc.IBAction
    def accountMenuAction_(self, sender):
        viewer = self._selected
        if viewer is None:
            return

        wanted = str(sender.representedObject() or '')
        account = next((a for a in self._switchableAccounts() if str(a.id) == wanted), None)
        if account is None:
            BlinkLogger().log_error('Account %s is no longer available' % wanted)
            return

        try:
            changed = viewer.setAccount(account)
        except Exception as e:
            BlinkLogger().log_error('Cannot move the conversation to %s: %s' % (wanted, e))
            return

        if not changed:
            return

        # The header names the account, and the lock is per account too --
        # a conversation that can be PGP encrypted from one account may
        # not be from another.
        self._setInfoLine(viewer)
        self.updateEncryptionWidgets(viewer)
        self.updateLocationButton(viewer)

    # -- target address ------------------------------------------------------

    @objc.python_method
    def _contactForViewer(self, viewer):
        """The address book contact this conversation is with, or None.

        The row selected in the list first: one address can belong to more
        than one contact, and the one the user clicked is the one whose
        other addresses they mean. Then the contact the conversation was
        opened with, then the first contact holding the address.
        """
        if viewer is None or getattr(viewer, 'account', None) is BonjourAccount():
            return None
        remote = str(getattr(viewer, 'remote_uri', '') or '')
        if not remote:
            return None
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
        except Exception:
            return None
        key = manager._canonical_uri(remote)

        try:
            cwc = NSApp.delegate().contactsWindowController
        except Exception:
            cwc = None

        def candidates():
            # Lazily: this runs on every header layout, live resizing
            # included, and the last one walks the whole contact list.
            if cwc is not None:
                try:
                    yield from cwc.getSelectedContacts()[:1]
                except Exception:
                    pass
            yield getattr(viewer, 'contact', None)
            if cwc is not None:
                try:
                    yield cwc.getFirstContactMatchingURI(remote, exact_match=True)
                except Exception:
                    pass

        for contact in candidates():
            if contact is None or type(contact).__name__ == 'BonjourBlinkContact':
                continue
            try:
                uris = manager.contactMessageURIs(contact)
            except Exception:
                continue
            if any(manager._canonical_uri(uri) == key for uri in uris):
                return contact
        return None

    @objc.python_method
    def _targetChoices(self, viewer):
        """[(address to send to, address as stored, type)] for the header menu.

        Empty unless the conversation is with a contact of ours; one entry
        is no choice and the address stays a plain label.
        """
        contact = self._contactForViewer(viewer)
        if contact is None:
            return []
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
            usable = set(manager._canonical_uri(uri) for uri in manager.contactMessageURIs(contact))
            choices = []
            seen = set()
            for entry in list(getattr(contact, 'uris', None) or []):
                stored = str(getattr(entry, 'uri', '') or '').strip()
                key = manager._canonical_uri(stored)
                if key not in usable or key in seen:
                    continue
                seen.add(key)
                kind = str(getattr(entry, 'type', '') or 'SIP')
                target = stored + ';xmpp' if kind.lower() == 'xmpp' and ';xmpp' not in stored else stored
                choices.append((target, stored, kind))
            return choices
        except Exception as e:
            BlinkLogger().log_error('Cannot list the addresses of %s: %s'
                                    % (getattr(contact, 'name', '?'), e))
            return []

    @objc.python_method
    def showTargetMenu_(self, sender):
        viewer = self._selected
        choices = self._targetChoices(viewer)
        if len(choices) < 2:
            return

        from ContactMangler import mangled_uri
        from SMSWindowManager import SMSWindowManager
        manager = SMSWindowManager()
        current = manager._canonical_uri(str(getattr(viewer, 'remote_uri', '') or ''))
        contact = self._contactForViewer(viewer)
        default = getattr(getattr(contact, 'default_uri', None), 'uri', None)
        if default is None:
            default = getattr(getattr(getattr(contact, 'uris', None), 'default', None), 'uri', None)
        default = manager._canonical_uri(default) if default else None

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        title = menu.addItemWithTitle_action_keyEquivalent_(
            NSLocalizedString("Send messages to:", "Menu item"), None, '')
        title.setEnabled_(False)

        for target, stored, kind in choices:
            key = manager._canonical_uri(stored)
            label = mangled_uri(stored)
            if kind.upper() != 'SIP':
                label = '%s (%s)' % (label, kind)
            if key == default:
                label = NSLocalizedString("%s (default)", "Menu item") % label
            item = menu.addItemWithTitle_action_keyEquivalent_(label, 'targetMenuAction:', '')
            item.setTarget_(self)
            item.setRepresentedObject_(target)
            # As in the account menu: the one in use is ticked, and not
            # something to click.
            item.setState_(1 if key == current else 0)
            item.setEnabled_(key != current)

        try:
            origin = NSPoint(0, sender.frame().size.height + 2.0)
            menu.popUpMenuPositioningItem_atLocation_inView_(None, origin, sender)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the address menu: %s' % e)

    @objc.IBAction
    def targetMenuAction_(self, sender):
        """Continue the conversation on another address of the same contact.

        A conversation is keyed by address, so this is a switch to the
        conversation with that address: an open one if there is one, else the
        one on screen is moved to it (SMSViewController.setTarget). The
        transcript is the contact's either way. The account is the one that address was last messaged
        from, else the one in use here.
        """
        viewer = self._selected
        if viewer is None:
            return
        uri = str(sender.representedObject() or '')
        contact = self._contactForViewer(viewer)
        if not uri or contact is None:
            return

        try:
            from SMSWindowManager import SMSWindowManager
            from util import normalize_sip_uri_for_outgoing_session
            manager = SMSWindowManager()
            cwc = NSApp.delegate().contactsWindowController

            account = manager.accountForRemoteURI(uri) or viewer.account
            try:
                account = cwc.messagingAccountFor(account, contact)
            except Exception:
                pass
            if account is None:
                cwc.reportNoMessagingAccount(getattr(contact, 'name', '') or uri)
                return

            target = normalize_sip_uri_for_outgoing_session(uri, account)
            if not target:
                BlinkLogger().log_error('Cannot send messages to %s: not a valid address' % uri)
                return

            # Before the switch, so everything that asks which address this
            # contact is talked to over -- the row being clicked again, a
            # restart of the pane -- already agrees with the header.
            manager.pickMessageURIForContact(contact, uri)
            previous = getattr(viewer, 'remote_uri', '?')

            new = manager.openViewerForURI(str(target))
            if new is None:
                new = manager.viewerForTarget(target, getattr(contact, 'name', None) or '',
                                              account, selected_contact=contact)
            if new is None:
                return
            manager.presentViewer(new, focus=True, note_new_message=False)
            self.selectViewer(new)
            BlinkLogger().log_info('Messages to %s are now sent to %s (was %s)'
                                   % (getattr(contact, 'name', '?'),
                                      getattr(new, 'remote_uri', uri),
                                      previous))
        except Exception as e:
            BlinkLogger().log_error('Cannot switch the conversation to %s: %s' % (uri, e))

    # -- encryption --------------------------------------------------------

    @objc.python_method
    def _publicKeyForViewer(self, viewer):
        """(armoured public key, OpenPGP key id) for the peer, or (None, None).

        The key id is the key's own -- the last 16 hex of its fingerprint --
        which is what Sylk Mobile prints, what the Edit Contact panel shows
        and what the key says about itself. One derivation everywhere,
        because an id computed a second way compares equal to nothing.
        """
        if viewer is None:
            return (None, None)
        uri = str(getattr(viewer, 'remote_uri', '') or '').strip()
        if not uri:
            return (None, None)
        try:
            from resources import ApplicationData
            from MessageHost import public_key_id
            path = os.path.join(ApplicationData.get('keys'), '%s.pubkey' % uri)
            if not os.path.exists(path):
                return (None, None)
            with open(path, 'rb') as key_file:
                data = key_file.read()
        except Exception as e:
            BlinkLogger().log_error('Cannot read the public key of %s: %s' % (uri, e))
            return (None, None)
        if not data:
            return (None, None)
        return (data.decode('utf-8', 'replace'), public_key_id(data))

    @objc.IBAction
    def showPublicKey_(self, sender):
        """The peer's public key, to look at and to copy."""
        viewer = self._selected
        key_text, key_id = self._publicKeyForViewer(viewer)
        if not key_text:
            return
        # The contact in place of the application icon: the panel is about
        # one person's key, and the Blink logo says nothing about whose it
        # is. Falls back to the logo if there is no avatar to draw.
        try:
            avatar = avatar_image(self._owner.iconPathForURI(str(viewer.remote_uri)),
                                  self.displayNameFor(viewer), PANEL_AVATAR_SIZE)
        except Exception as e:
            BlinkLogger().log_error('Cannot draw the avatar for the key panel: %s' % e)
            avatar = None
        show_public_key_panel(key_text, key_id, self.displayNameFor(viewer), avatar)

    @objc.python_method
    def _pgpActive(self, viewer):
        """Whether messages in this conversation are PGP encrypted.

        The conversation's own flag first, and then the three things that
        actually decide it -- PGP on for the account, our private key, the
        remote party's public key -- because the flag is also written per
        message: one plaintext message clears it, while the keys that make
        everything we send encrypted are still sitting there. What the lock
        reports is the state of the conversation, so a key arriving turns
        it green and a plaintext message does not turn it grey.
        """
        if viewer is None:
            return False
        if getattr(viewer, 'pgp_encrypted', False):
            return True
        try:
            account = getattr(viewer, 'account', None)
            if not pgp_enabled_for_account(account):
                return False
            private_key = getattr(viewer, 'private_key', None) \
                or getattr(getattr(account, 'sms', None), 'private_key', None)
            return bool(private_key) and bool(getattr(viewer, 'public_key', None))
        except Exception:
            return False

    @objc.python_method
    def _encryptionAvailability(self, viewer):
        """(OTR usable, PGP usable) for one conversation.

        Both are per account, and an account with a mechanism switched off
        must not be offered it: a menu item that cannot work is worse than
        no item, because the user clicks it and nothing happens. The
        exception in both directions is a conversation that is already
        encrypted -- what is running stays visible and, for OTR, stays
        switchable off, so that changing a setting can never trap somebody
        inside a session they cannot end.
        """
        if viewer is None:
            return (False, False)
        try:
            from sipsimple.configuration.settings import SIPSimpleSettings
            account = getattr(viewer, 'account', None)
            otr = getattr(viewer, 'encryption', None)
            otr_active = bool(getattr(otr, 'active', False))
            otr_available = otr_active or (
                bool(SIPSimpleSettings().chat.enable_encryption)
                and otr_enabled_for_account(account))
            pgp_available = self._pgpActive(viewer) or pgp_enabled_for_account(account)
            return (bool(otr_available), bool(pgp_available))
        except Exception as e:
            BlinkLogger().log_error('Cannot read the encryption settings: %s' % e)
            return (False, False)

    @objc.IBAction
    def showEncryptionMenu_(self, sender):
        """The encryption menu the tabbed window had, on the lock icon.

        Built here rather than loaded from SMSSession.xib: the pane has no
        nib, and the menu is a dozen items whose state is worked out at
        open time anyway. The tags match the old menu exactly, because the
        conversation still answers them through the same
        userClickedEncryptionMenu_.
        """
        viewer = self._selected
        if viewer is None:
            return
        menu = self._buildEncryptionMenu(viewer)
        if menu.numberOfItems() == 0:
            # Both mechanisms off for this account: the button should be
            # hidden already, and an empty menu popping up would be the
            # visible half of a bug rather than a feature.
            return
        try:
            origin = NSPoint(0, sender.frame().size.height + 2.0)
            menu.popUpMenuPositioningItem_atLocation_inView_(None, origin, sender)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the encryption menu: %s' % e)

    @objc.python_method
    def _encryptionItem(self, menu, title, tag, enabled=True, state=False):
        item = menu.addItemWithTitle_action_keyEquivalent_(title, 'encryptionMenuAction:', '')
        item.setTag_(tag)
        item.setTarget_(self)
        item.setEnabled_(bool(enabled))
        item.setState_(1 if state else 0)
        return item

    @objc.python_method
    def _buildEncryptionMenu(self, viewer):
        """The encryption menu for one conversation.

        Only what the account can actually do gets in: with OTR off for the
        account (or off globally in Chat preferences) no OTR item is built,
        with PGP off no PGP item, and with both off the menu comes out
        empty -- which is the same condition that hides the lock, so the
        empty menu is never reachable.
        """
        otr = viewer.encryption
        name = self.displayNameFor(viewer)
        otr_available, pgp_available = self._encryptionAvailability(viewer)

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        if otr_available:
            # A session that IS encrypted always keeps its deactivate item,
            # whatever the settings now say, so that turning a setting off
            # can never trap the user inside an OTR session.
            self._encryptionItem(
                menu,
                NSLocalizedString("Deactivate OTR encryption for this session", "Menu item")
                if otr.active else
                NSLocalizedString("Activate OTR encryption for this session", "Menu item"),
                1)

            if otr.active:
                self._encryptionItem(
                    menu, NSLocalizedString("My fingerprint is %s", "Menu item")
                    % str(otr.key_fingerprint), 2, enabled=False)
                if otr.peer_fingerprint:
                    self._encryptionItem(
                        menu, NSLocalizedString("%s's fingerprint is %s", "Menu item")
                        % (name, otr.peer_fingerprint), 4, enabled=False)
                    self._encryptionItem(
                        menu, NSLocalizedString("I trust the remote identity", "Menu item"),
                        5, state=otr.verified)
                    self._encryptionItem(
                        menu, NSLocalizedString("Validate the identity of %s", "Menu item") % name,
                        6)
                # OTR is not journalled, and that is a property of the
                # session worth stating where it is switched on.
                note = menu.addItemWithTitle_action_keyEquivalent_(
                    NSLocalizedString("Messages are not stored on the server", "Menu item"),
                    None, '')
                note.setEnabled_(False)

            self._encryptionItem(menu, NSLocalizedString("About OTR protocol", "Menu item"), 7)

        if pgp_available:
            if menu.numberOfItems():
                menu.addItem_(NSMenuItem.separatorItem())
            if self._pgpActive(viewer):
                self._encryptionItem(
                    menu, NSLocalizedString("PGP encryption active", "Menu item"), 9, enabled=False)
            key_id = self._publicKeyForViewer(viewer)[1]
            if key_id:
                # Its own action rather than a tag: this one opens a panel
                # here instead of asking the conversation to do something.
                item = menu.addItemWithTitle_action_keyEquivalent_(
                    NSLocalizedString("PGP key ID %s", "Menu item") % key_id,
                    'showPublicKey:', '')
                item.setTarget_(self)
                item.setEnabled_(True)

            if '@' in str(viewer.remote_uri):
                self._encryptionItem(
                    menu, NSLocalizedString("Lookup PGP public key", "Menu item"), 11)
                self._encryptionItem(
                    menu, NSLocalizedString("Send my PGP public key", "Menu item"), 12)
            self._encryptionItem(menu, NSLocalizedString("About PGP protocol", "Menu item"), 10)

        return menu

    @objc.IBAction
    def encryptionMenuAction_(self, sender):
        viewer = self._selected
        if viewer is None:
            return
        try:
            viewer.userClickedEncryptionMenu_(sender)
        except Exception as e:
            BlinkLogger().log_error('Encryption menu action failed: %s' % e)
        self.updateEncryptionWidgets(viewer)

    # -- outgoing files ----------------------------------------------------

    @objc.python_method
    def canReceiveDroppedFiles(self):
        viewer = self._selected
        return viewer is not None and getattr(viewer, 'canSendFiles', lambda: False)()

    @objc.python_method
    def viewerForDragSource(self, source):
        """The conversation a dragged message bubble came from, or None.

        Found by asking which open conversation owns the bubble's renderer
        rather than by giving every bubble a back-pointer to its viewer:
        the bubble already knows its renderer, the pane already knows its
        viewers, and one more reference cycle through a view that is
        created and destroyed by the thousand is not worth the tidier
        lookup.
        """
        renderer = getattr(source, 'renderer', None)
        if renderer is None:
            return None
        for viewer in self._viewers:
            if getattr(viewer, 'chatViewController', None) is renderer:
                return viewer
        return None

    @objc.python_method
    def dragCameFromSelectedConversation(self, source):
        """True when a drag started in the conversation now on screen."""
        viewer = self.viewerForDragSource(source)
        return viewer is not None and viewer is self._selected

    @objc.python_method
    def dragOriginURI(self, source):
        """The address of the conversation a drag started in, or None."""
        viewer = self.viewerForDragSource(source)
        if viewer is None:
            return None
        return str(getattr(viewer, 'remote_uri', '') or '') or None

    @objc.python_method
    def sendFiles(self, paths):
        """Hand dropped or chosen files to the conversation on screen."""
        viewer = self._selected
        if viewer is None or not hasattr(viewer, 'sendFiles'):
            return False
        try:
            return bool(viewer.sendFiles(paths))
        except Exception as e:
            BlinkLogger().log_error('Cannot send the dropped files: %s' % e)
            return False

    # -- history navigator ------------------------------------------------

    # -- location ----------------------------------------------------------

    @objc.python_method
    def sylkServerDetected(self, viewer):
        """Whether this conversation's account is served by a SylkServer.

        The tell is `sms.history_url`: it is not configured by hand but
        arrives in an `application/sylk-api-token` message the server
        sends after registration, alongside the journal token. So a
        non-empty value means a SylkServer introduced itself on this
        account, which is exactly the question -- location sharing rides
        the server's relay and its push, and against a plain SIP proxy
        the pin would offer something that quietly goes nowhere.
        """
        account = getattr(viewer, 'account', None) if viewer is not None else None
        if account is None:
            return False
        try:
            return bool(account.sms.history_url)
        except AttributeError:
            # BonjourAccount, and any account whose settings predate the
            # journal. Neither has a server behind it.
            return False

    @objc.python_method
    def updateLocationButton(self, viewer):
        """Show or hide the pin for the conversation now on screen."""
        button = getattr(self, 'locationButton', None)
        if button is None:
            return
        show = viewer is not None and self.sylkServerDetected(viewer) and not self.isConferenceViewer(viewer)
        if bool(button.isHidden()) != (not show):
            BlinkLogger().log_debug(
                'Location pin %s for %s' % ('shown' if show else 'hidden',
                                            getattr(viewer, 'remote_uri', None)))
        button.setHidden_(not show)
        self._layoutHeaderButtons()

    @objc.python_method
    def isConferenceViewer(self, viewer):
        if viewer is None:
            return False
        check = getattr(viewer, 'isConferenceRoom', None)
        try:
            return bool(check()) if check is not None else False
        except Exception:
            return False

    @objc.python_method
    def updateConferenceRoomMode(self, viewer):
        """A conference room keeps its transcript here, but it is joined over
        MSRP, so the composer is disabled, the pin hidden and the handset
        joins the room with audio and chat (no video)."""
        conference = self.isConferenceViewer(viewer)
        controller = getattr(viewer, 'chatViewController', None) if viewer is not None else None
        set_read_only = getattr(controller, 'setComposerReadOnly', None)
        if set_read_only is not None:
            set_read_only(conference, NSLocalizedString("Conference rooms are joined from the contact list (Connect with Chat)", "Tooltip"))
        if not conference:
            return
        control = getattr(self, 'callSegment', None)
        if control is not None:
            control.setEnabled_forSegment_(False, 1)
            control.cell().setToolTip_forSegment_(NSLocalizedString("Connect with Audio + Chat", "Tooltip"), 0)
        button = getattr(self, 'locationButton', None)
        if button is not None and not button.isHidden():
            button.setHidden_(True)
            self._layoutHeaderButtons()

    @objc.python_method
    def updateCallButton(self, viewer):
        """Show the handset and the camera only while a conversation is on screen.

        The camera also needs video to be available at all: with it
        disabled the call would be refused, and the button would be the
        dead kind this row does not keep.
        """
        control = getattr(self, 'callSegment', None)
        if control is not None:
            control.setHidden_(viewer is None)
            control.setEnabled_forSegment_(viewer is not None and self._videoSupported(), 1)
            self.updateCallSegmentState()
        self._layoutHeaderButtons()

    @objc.python_method
    def _videoSupported(self):
        try:
            manager = NSApp.delegate().contactsWindowController.sessionControllersManager
            return bool(manager.isMediaTypeSupported('video'))
        except Exception:
            return False

    @objc.python_method
    def updateStopPlaybackButton(self):
        """Show the stop square only while something is playing.

        Deliberately not asked whether the clip belongs to the conversation
        on screen: it is one player for the whole application, and the case
        this button exists for is the clip that is still playing in a
        conversation the user has already clicked away from.
        """
        button = getattr(self, 'stopPlaybackButton', None)
        if button is None:
            return
        button.setHidden_(not playback_monitor().is_playing())
        self._layoutHeaderButtons()

    @objc.IBAction
    def stopPlayback_(self, sender):
        playback_monitor().stop()

    @objc.IBAction
    def startAudioCall_(self, sender):
        self._startCall('audio')

    @objc.IBAction
    def startVideoCall_(self, sender):
        self._startCall('video')

    @objc.python_method
    def _startCall(self, media_type):
        """Call whoever is on screen, from the account they were reached on.

        The conversation's own account rather than the active one: this
        address is the one the contact has been talking to, and calling
        from another shows them somebody they may not recognise.
        """
        viewer = self._selected
        if viewer is None:
            return

        account = getattr(viewer, 'account', None)
        target = getattr(viewer, 'remote_uri', None)
        if self.isConferenceViewer(viewer):
            if media_type == 'audio' and target:
                NSApp.delegate().contactsWindowController.connectToConference(target, ("chat", "audio"))
            return
        if account is BonjourAccount():
            # A neighbour is addressed by the whole URI: their user@host is
            # a link-local address carrying a port, and the bare pair would
            # be handed to a proxy that has never heard of them.
            target = str(getattr(viewer, 'target_uri', '') or target)
        if not target:
            BlinkLogger().log_error('Cannot call: the conversation has no address')
            return

        try:
            NSApp.delegate().contactsWindowController.startSessionWithTarget(
                target, media_type=media_type,
                local_uri=str(account.id) if account is not None else None,
                selected_contact=getattr(viewer, 'contact', None),
                display_name=getattr(viewer, 'display_name', '') or '')
        except Exception as e:
            BlinkLogger().log_error('Cannot start a %s call to %s: %s' % (media_type, target, e))

    @objc.IBAction
    def showLocationMenu_(self, sender):
        """The pin's menu: send mine, or ask for theirs.

        Both items are built every time rather than kept around: whether
        this Mac can produce a fix depends on a system setting and on a
        permission the user may grant while the app is running, and a menu
        built once at launch would still be saying no afterwards.
        """
        viewer = self._selected
        if viewer is None:
            return

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        if self._locationSharingEnabled():
            send = menu.addItemWithTitle_action_keyEquivalent_(
                NSLocalizedString("Send Current Location", "Menu item"),
                'sendCurrentLocation:', '')
            send.setTarget_(self)

            # A reason, in the item's own tooltip, rather than an item that is
            # simply dead: "greyed out and no explanation" is the version of
            # this people report as broken.
            reason = self._locationUnavailableReason()
            if reason:
                send.setEnabled_(False)
                send.setToolTip_(reason)

        request = menu.addItemWithTitle_action_keyEquivalent_(
            NSLocalizedString("Request Location", "Menu item"),
            'requestPeerLocation:', '')
        request.setTarget_(self)

        try:
            origin = NSPoint(0, sender.frame().size.height + 2.0)
            menu.popUpMenuPositioningItem_atLocation_inView_(None, origin, sender)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the location menu: %s' % e)

    @objc.python_method
    def _locationSharingEnabled(self):
        """Whether this build may send our own location (off in Blink Pro,
        which can still ask the other side for theirs)."""
        return getattr(NSApp.delegate(), 'location_sharing_enabled', True)

    @objc.python_method
    def _locationUnavailableReason(self):
        """Why this Mac cannot produce a fix, or None if it can.

        Imported here rather than at module scope so a CoreLocation that
        will not load costs a disabled menu item instead of a pane that
        will not build.
        """
        try:
            from MacLocation import unavailable_reason
        except Exception as e:
            BlinkLogger().log_info('Location support is not available: %s' % e)
            return NSLocalizedString("This build has no location support", "Label")
        try:
            return unavailable_reason()
        except Exception as e:
            BlinkLogger().log_error('Cannot tell whether location is available: %s' % e)
            return NSLocalizedString("Location is not available", "Label")

    @objc.IBAction
    def sendCurrentLocation_(self, sender):
        """Ask macOS where we are, then send it to whoever is on screen.

        A fix takes seconds, so the conversation is remembered and checked
        again when the answer comes: someone who clicks a different contact
        while the Mac is still looking must not have their location sent
        to that one.
        """
        viewer = self._selected
        if viewer is None or not self._locationSharingEnabled():
            return
        try:
            from MacLocation import current_location
        except Exception as e:
            BlinkLogger().log_error('Cannot import location support: %s' % e)
            return

        target = viewer
        uri = getattr(viewer, 'remote_uri', '')

        def answered(coords, error):
            if coords is None:
                BlinkLogger().log_error('No location to send to %s: %s' % (uri, error))
                self._noteInConversation(
                    target,
                    NSLocalizedString("Could not get your location: %s", "Label") % error,
                    is_error=True)
                return
            if target not in self._viewers:
                BlinkLogger().log_info('Location arrived after %s was closed; not sent' % uri)
                return
            try:
                target.send_location_once(coords)
            except Exception as e:
                BlinkLogger().log_error('Cannot send a location to %s: %s' % (uri, e))

        # Asked before the fix rather than after it: send_location_once
        # would ask too, but by then the transcript already says the
        # location is on its way, and cancelling would leave that note
        # standing over nothing.
        try:
            if not viewer.confirmOutgoingAccount():
                return
        except Exception as e:
            BlinkLogger().log_error('Cannot settle the account for %s: %s' % (uri, e))

        self._noteInConversation(
            target, NSLocalizedString("\U0001F4CD Getting your location\u2026", "Label"))
        current_location(answered)

    @objc.IBAction
    def requestPeerLocation_(self, sender):
        """Ask the other side to share theirs. Nothing local is needed."""
        viewer = self._selected
        if viewer is None:
            return
        try:
            viewer.send_location_request()
        except Exception as e:
            BlinkLogger().log_error('Cannot request a location from %s: %s'
                                    % (getattr(viewer, 'remote_uri', '?'), e))

    @objc.python_method
    def _noteInConversation(self, viewer, text, is_error=False):
        """A one-line note in a conversation's transcript, best effort.

        Not persisted: "getting your location" is true for a few seconds
        and meaningless in replayed history, which is why sylk-mobile shows
        the same note through renderSystemMessage rather than storing it.
        """
        try:
            viewer.chatViewController.showSystemMessage(text, is_error=is_error)
        except Exception as e:
            BlinkLogger().log_debug('Cannot show a location note: %s' % e)

    @objc.IBAction
    def showHistoryDates_(self, sender):
        """Ask the conversation which days it has, then put them in a menu.

        The index is read from the database, so it is fetched rather than
        held: a conversation gains days while it is open, and a menu built
        once at launch would go stale the first time someone wrote.
        """
        viewer = self._selected
        if viewer is None or not hasattr(viewer, 'load_history_date_index'):
            return
        button = sender

        def ready(days):
            self._presentHistoryMenu(viewer, days, button)

        viewer.load_history_date_index(ready)

    @objc.python_method
    def _presentHistoryMenu(self, viewer, days, button):
        if viewer is not self._selected:
            return                      # they changed conversation meanwhile

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        latest = menu.addItemWithTitle_action_keyEquivalent_(
            NSLocalizedString("Jump to Latest", "Menu item"), 'jumpToHistoryDate:', '')
        latest.setTarget_(self)
        latest.setRepresentedObject_('')

        if not days:
            menu.addItem_(NSMenuItem.separatorItem())
            empty = menu.addItemWithTitle_action_keyEquivalent_(
                NSLocalizedString("No stored messages", "Menu item"), None, '')
            empty.setEnabled_(False)
        else:
            menu.addItem_(NSMenuItem.separatorItem())
            for year, months in self._groupDays(days):
                year_item = menu.addItemWithTitle_action_keyEquivalent_(year, None, '')
                year_menu = NSMenu.alloc().init()
                year_menu.setAutoenablesItems_(False)
                for month, month_days in months:
                    month_item = year_menu.addItemWithTitle_action_keyEquivalent_(
                        self._monthTitle(month, len(month_days)), 'jumpToHistoryDate:', '')
                    month_item.setTarget_(self)
                    # the month lands on its LAST day, which is where the
                    # month's conversation ended
                    month_item.setRepresentedObject_(month_days[0])
                    day_menu = NSMenu.alloc().init()
                    day_menu.setAutoenablesItems_(False)
                    for day in month_days:
                        day_item = day_menu.addItemWithTitle_action_keyEquivalent_(
                            day, 'jumpToHistoryDate:', '')
                        day_item.setTarget_(self)
                        day_item.setRepresentedObject_(day)
                    year_menu.setSubmenu_forItem_(day_menu, month_item)
                menu.setSubmenu_forItem_(year_menu, year_item)

        try:
            origin = NSPoint(0, button.frame().size.height + 2.0)
            menu.popUpMenuPositioningItem_atLocation_inView_(None, origin, button)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the history menu: %s' % e)

    @objc.python_method
    def _groupDays(self, days):
        """[(year, [(month, [day, ...]), ...]), ...], newest first throughout."""
        years = []
        index = {}
        for day in days:
            parts = str(day).split('-')
            if len(parts) < 2:
                continue
            year, month = parts[0], parts[1]
            if year not in index:
                index[year] = {}
                years.append(year)
            index[year].setdefault(month, []).append(str(day))
        return [(year, [(month, index[year][month])
                        for month in sorted(index[year], reverse=True)])
                for year in years]

    @objc.python_method
    def _monthTitle(self, month, day_count):
        try:
            name = NSLocalizedString(MONTH_NAMES[int(month) - 1], "Month name")
        except (ValueError, IndexError):
            name = str(month)
        return '%s (%d)' % (name, day_count)

    @objc.IBAction
    def jumpToHistoryDate_(self, sender):
        viewer = self._selected
        if viewer is None or not hasattr(viewer, 'jump_to_history_date'):
            return
        target = sender.representedObject()
        viewer.jump_to_history_date(str(target) if target else None)

    @objc.python_method
    def _label(self, frame, font, colour, cls=NSTextField):
        field = cls.alloc().initWithFrame_(frame)
        field.setEditable_(False)
        field.setSelectable_(False)
        field.setBordered_(False)
        field.setBezeled_(False)
        field.setDrawsBackground_(False)
        field.setFont_(font)
        field.setTextColor_(colour)
        field.cell().setLineBreakMode_(NSLineBreakByTruncatingTail)
        field.setStringValue_('')
        return field

    @objc.python_method
    def bringToFront(self, focus=True):
        """Presenting a conversation reveals the messages pane."""
        self._owner.showMessagesPane()
        if focus:
            self._owner.window().makeKeyAndOrderFront_(None)

    # -- host protocol ----------------------------------------------------

    def window(self):
        return self._owner.window()

    @property
    def viewers(self):
        return list(self._viewers)

    @objc.python_method
    def selectedSessionController(self):
        return self._selected

    @objc.python_method
    def addViewer(self, viewer, focusTab=False):
        if viewer in self._viewers:
            if focusTab:
                self.selectViewer(viewer)
            return

        self._viewers.append(viewer)
        content = viewer.getContentView()
        self._content_views[viewer] = content
        content.setHidden_(True)
        content.setFrame_(self.conversationContainer.bounds())
        content.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        self.conversationContainer.addSubview_(content)
        BlinkLogger().log_debug('Messages pane: added conversation with %s' % viewer.remote_uri)

        if focusTab or self._selected is None:
            self.selectViewer(viewer)

    def removeViewer_(self, viewer):
        content = self._content_views.pop(viewer, None)
        if content is not None:
            content.removeFromSuperview()
        if viewer in self._viewers:
            self._viewers.remove(viewer)
        self._unread.pop(viewer, None)
        if self._selected is viewer:
            # Nothing is selected in its place. The only way a conversation
            # is removed from the pane is the user deleting it, and jumping
            # to whoever happens to be first in the list answers a question
            # they did not ask: they deleted a conversation, they did not
            # ask to read another one, and the next thing they see should
            # not be somebody else's messages appearing where the deleted
            # ones were. The pane shows its "choose a contact" state and
            # waits.
            self._selected = None
            self.selectViewer(None)
        if not self._viewers:
            # Nothing left to show. A pane standing open on "Select a
            # contact to see messages" after the conversation it was
            # showing has been deleted is a window half full of nothing.
            try:
                self._owner.hideMessagesPane()
            except Exception as e:
                BlinkLogger().log_error('Cannot close the messages pane: %s' % e)

    @objc.python_method
    def noteNewMessageForSession_(self, session):
        if self.isConversationVisible(session):
            self.conversationBecameVisible(session)
            return
        self._unread[session] = self._unread.get(session, 0) + 1
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
            # The conversation key, not the address: a Bonjour neighbour's
            # badge is filed under their instance id, and remote_uri is the
            # link-local address they happen to answer on -- counting against
            # it bumped a key no contact row reads.
            manager.noteUnreadMessage(manager.conversationKeyFor(session))
        except Exception as e:
            BlinkLogger().log_error('Cannot bump unread for %s: %s' % (session, e))

    @objc.python_method
    def noteNoMessageForSession_(self, session):
        self._unread.pop(session, None)
        self._clearUnread(session)

    @objc.python_method
    def noteView_isComposing_(self, viewer, flag):
        """Remote typing indicator for one conversation.

        Only the selected conversation has a header to draw in; the state
        itself is held by the manager, keyed by URI, and the contact rows
        show the rest. Which is also why this reads it back rather than
        taking `flag`: the header has to be right when the user SELECTS a
        conversation someone is already typing at, and nothing will repeat
        that state until the sender's next refresh a minute later.
        """
        if viewer is not self._selected:
            return
        self._setInfoLine(viewer)

    @objc.python_method
    def updateEncryptionWidgets(self, viewer=None):
        """Set the lock to the state of the conversation.

        Green for OTR verified or PGP encrypted, red for an OTR session
        whose peer is not verified yet, grey for everything else -- off,
        not negotiated, or a state that could not be read. Grey rather
        than gone: the lock used to be cleared to no image, which on a
        borderless image-only button means it vanishes, so the header lost
        a control and said nothing about whether the conversation was
        protected.

        It is hidden in exactly one case, decided by the account rather
        than by the conversation: both OTR and PGP switched off, where
        there is no state to report and nothing in the menu to act on.
        """
        viewer = viewer or self._selected
        otr_available, pgp_available = self._encryptionAvailability(viewer)
        if not otr_available and not pgp_available:
            # Nothing this account can do, or nothing selected: a lock that
            # opens an empty menu says less than no lock at all. This is the
            # ONLY case in which it goes away -- an encryption state that is
            # merely off or unknown keeps the grey lock.
            self.encryptionButton.setHidden_(True)
            self._layoutHeaderButtons()
            return

        name = 'locked-gray.png'
        tooltip = NSLocalizedString("Encryption", "Tooltip")
        if viewer is not None:
            tooltip = NSLocalizedString("Not encrypted", "Tooltip")
            try:
                otr = getattr(viewer, 'encryption', None)
                if getattr(otr, 'active', False):
                    # Red until the remote identity has been verified, green
                    # once it has -- the same distinction the bubbles draw.
                    # Ignoring `verified` here left the header claiming an
                    # unverified session while every bubble said otherwise.
                    if getattr(otr, 'verified', False):
                        name = 'locked-green.png'
                        tooltip = NSLocalizedString("Encrypted and verified", "Tooltip")
                    else:
                        name = 'locked-red.png'
                        tooltip = NSLocalizedString("Encrypted, remote identity not verified", "Tooltip")
                elif self._pgpActive(viewer):
                    name = 'locked-green.png'
                    tooltip = NSLocalizedString("Encrypted with PGP", "Tooltip")
            except Exception:
                # A state we cannot read is not a state we may claim: keep
                # the grey lock rather than guess at a coloured one.
                name = 'locked-gray.png'
                tooltip = NSLocalizedString("Encryption state is unknown", "Tooltip")

        image = None
        try:
            from resources import Resources
            from AppKit import NSImage
            image = NSImage.alloc().initWithContentsOfFile_(Resources.get(name))
        except Exception:
            image = None

        if image is not None:
            # The lock artwork is far larger than the header; a borderless
            # NSButton draws it at natural size, which is why it came out as
            # a huge lock floating over the drawer.
            image.setSize_(NSMakeSize(LOCK_BADGE_IMAGE, LOCK_BADGE_IMAGE))
            self.encryptionButton.setImagePosition_(NSImageOnly)
            self.encryptionButton.setTitle_('')
            self.encryptionButton.setImage_(image)
        else:
            # Missing artwork is not a reason for the control to vanish
            # either: a text lock keeps the menu reachable.
            self.encryptionButton.setImage_(None)
            self.encryptionButton.setImagePosition_(NSNoImage)
            self.encryptionButton.setAttributedTitle_(
                NSAttributedString.alloc().initWithString_attributes_(
                    LOCK_GLYPH,
                    {NSFontAttributeName: NSFont.systemFontOfSize_(LOCK_SIZE - 2.0),
                     NSForegroundColorAttributeName: NSColor.secondaryLabelColor()}))

        # Dimmed, not gone, while there is nothing to report. It stays
        # clickable as long as a conversation is selected, because the menu
        # behind it is what turns encryption on.
        self.encryptionButton.setAlphaValue_(1.0 if name != 'locked-gray.png' else 0.6)
        self._styleLockBadge()
        self.encryptionButton.setEnabled_(viewer is not None)
        self.encryptionButton.setHidden_(False)
        self.encryptionButton.setToolTip_(tooltip)
        self._layoutHeaderButtons()

    # -- selection --------------------------------------------------------

    @objc.python_method
    def selectViewer(self, viewer):
        if viewer is self._selected:
            # Not a no-op for the header: the same conversation can be
            # re-selected after its encryption has moved on (a key that
            # arrived, an OTR session that came up), and the lock has to
            # agree with the conversation rather than with when it was
            # last switched to.
            self.updateEncryptionWidgets(viewer)
            return

        previous = self._selected
        if previous is not None:
            content = self._content_views.get(previous)
            if content is not None:
                content.setHidden_(True)
            try:
                previous.not_read_queue_stop()
            except Exception:
                pass

        self._selected = viewer
        self.emptyLabel.setHidden_(viewer is not None)

        if viewer is None:
            self.nameLabel.setStringValue_('')
            self.avatarView.setAvatar(None, '')
            self.updateEncryptionWidgets(None)
            self.updateLocationButton(None)
            self.updateCallButton(None)
            self.placeHistoryButton(None)
            self._setInfoLine(None)
            BlinkLogger().log_info('Message pane: nothing selected%s'
                                   % ('' if previous is None else
                                      ' (was showing %s)' % self._conversationLabel(previous)))
            return

        from MessageHost import load_trace_tick, load_trace_bucket
        _t = load_trace_tick()
        content = self._content_views.get(viewer)
        if content is not None:
            content.setFrame_(self.conversationContainer.bounds())
            content.setHidden_(False)
        # Selecting IS opening: a conversation whose view was built in the
        # background deferred its history, and this is the moment it is due.
        try:
            viewer.replayHistoryIfNeeded()
        except AttributeError:
            pass
        # The view was framed while it was hidden, possibly against a
        # container that had no size yet. Anything the conversation placed
        # by hand has to be re-asserted now that it does -- the composer's
        # buttons, and the strip above the transcript: autoresizing a
        # hidden view through a zero-height container clamps the scroll
        # view's height, and on the way back up it grows over the range
        # label and the search field. This block used to sit inside the
        # except above, so it only ran for a viewer with no history replay.
        controller = getattr(viewer, 'chatViewController', None)
        if controller is not None:
            try:
                controller.ensureAttachButton()
            except AttributeError:
                pass
            except Exception as e:
                BlinkLogger().log_error('Cannot lay out the composer for %s: %s'
                                        % (viewer.remote_uri, e))
            try:
                controller.updateHistoryChrome()
            except AttributeError:
                pass
            except Exception as e:
                BlinkLogger().log_error('Cannot lay out the history chrome for %s: %s'
                                        % (viewer.remote_uri, e))

        load_trace_bucket('- show content', _t)
        _t = load_trace_tick()
        # Resolved once and used twice: the header label and the avatar's
        # initials are the same name, and working it out walks the address
        # book.
        name = self.contactNameFor(viewer)
        load_trace_bucket('-- contact name', _t)
        _t = load_trace_tick()
        self.nameLabel.setStringValue_(self.displayNameFor(viewer))
        self._loadAvatarFor(viewer, name)
        load_trace_bucket('- avatar', _t)
        _t = load_trace_tick()
        # Opening a conversation with no key for the other party is the one
        # moment worth asking the server for one: the user is about to
        # write to this address, and a key that arrives turns the lock
        # green before the first message rather than after it. Guarded to
        # one request per address per launch, so clicking down a contact
        # list does not send a lookup per click.
        try:
            viewer.requestPublicKeyIfMissing()
        except AttributeError:
            pass                        # a viewer that does not do PGP
        except Exception as e:
            BlinkLogger().log_error('Cannot look up the public key of %s: %s'
                                    % (getattr(viewer, 'remote_uri', None), e))
        load_trace_bucket('- key request', _t)
        _t = load_trace_tick()
        self.updateEncryptionWidgets(viewer)
        self.updateLocationButton(viewer)
        self.updateCallButton(viewer)
        self.updateConferenceRoomMode(viewer)
        self.placeHistoryButton(viewer)
        load_trace_bucket('- header widgets', _t)
        _t = load_trace_tick()
        # Last: the pill is placed against the end of the address, and how
        # much room the line has depends on which buttons ended up visible.
        self._setInfoLine(viewer)
        load_trace_bucket('- info line', _t)

        # One line per switch, saying what the pane is showing now and how
        # much of it: the key its rows are actually filed under, the account
        # it is on, and the number of messages the transcript is holding. A
        # conversation that comes up empty, or one whose key is not the one
        # the history was written under, is otherwise indistinguishable from
        # one that has nothing in it -- and the two need different answers.
        #
        # The conversation that LEFT goes last, in parentheses. It used to be
        # first, either side of an arrow, and that line was misread twice as
        # one conversation being redirected to another address -- two names,
        # two addresses and an account on one line, with nothing saying which
        # half was which. Two conversations on one line need labelling, not
        # punctuation.
        BlinkLogger().log_info('Message pane: showing %s, %s%s'
                               % (self._conversationLabel(viewer, name),
                                  self._messagesInViewSummary(viewer),
                                  '' if previous is None else
                                  ' (was showing %s)' % self._conversationLabel(previous)))

        self._logConversationLoad(viewer)

        if self.isConversationVisible(viewer):
            self.conversationBecameVisible(viewer)
        else:
            # Selecting a conversation IS reading it. conversationBecameVisible
            # is gated on the window being key and the pane being up, which is
            # right for starting the read-receipt queue and wrong for the
            # badge: the user has just picked this conversation out of the
            # list and is looking at the transcript, so a counter still
            # sitting on the row is telling them about messages that are on
            # the screen in front of them.
            self._unread.pop(viewer, None)
            self._clearUnread(viewer)

    @objc.python_method
    def _logConversationLoad(self, viewer):
        """What the conversation just switched to holds, beyond the bubbles.

        The switching line says how many messages are on screen; this says
        what the transcript was loaded from and what the strip above it is
        doing: stored total, whether history is still to replay, the filter,
        the categories on offer, and the chrome state.
        """
        controller = getattr(viewer, 'chatViewController', None)
        if controller is None:
            return
        try:
            stored = getattr(viewer, 'total_history_messages', None)
            categories = getattr(viewer, 'available_categories', None)
            BlinkLogger().log_info(
                'Message pane: %s loaded: stored=%s, from-history=%s, replay-pending=%s, '
                'more-history=%s, filter=%s, categories=%s, search=%r, note=%r'
                % (self._conversationLabel(viewer), stored,
                   getattr(viewer, 'message_count_from_history', None),
                   bool(getattr(viewer, 'history_replay_pending', False)),
                   bool(getattr(controller, '_more_history', False)),
                   getattr(controller, 'message_filter', None) or 'all',
                   ','.join(str(c) for c in categories) if categories else 'none',
                   getattr(controller, 'search_text', None),
                   getattr(controller, 'history_note', '')))
            BlinkLogger().log_info('Message pane: %s chrome: %s'
                                   % (self._conversationLabel(viewer),
                                      controller.historyChromeSummary()))
        except Exception as e:
            BlinkLogger().log_error('Cannot describe what %s loaded: %s'
                                    % (getattr(viewer, 'remote_uri', None), e))

    @objc.python_method
    def _conversationLabel(self, viewer, name=None):
        """How one conversation is named in the switching log.

        The name AND the key: a Bonjour neighbour is shown by name and
        filed under an instance id, so a line with only one of the two
        cannot be matched against what the history did.
        """
        if viewer is None:
            return 'nothing'
        try:
            key = str(viewer.conversation_peer_uri())
        except Exception:
            key = str(getattr(viewer, 'remote_uri', '') or '?')
        if name is None:
            name = str(getattr(viewer, 'display_name', '') or '')
        account = ''
        try:
            account = str(getattr(viewer.account, 'id', '') or '')
        except Exception:
            account = str(getattr(viewer, 'local_uri', '') or '')
        label = '%s <%s>' % (name, key) if name and name != key else key
        return '%s on %s' % (label, account) if account else label

    @objc.python_method
    def _messagesInViewSummary(self, viewer):
        """How much of a conversation is on screen, for the switching log."""
        controller = getattr(viewer, 'chatViewController', None)
        if controller is None:
            return 'no transcript'
        rendered = 0
        try:
            rendered = len(controller.rendered_messages)
        except Exception:
            rendered = 0
        try:
            first, last, in_view = controller.loadedMessageRange()
        except Exception:
            return '%d bubble(s) in view' % rendered
        notes = max(rendered - in_view, 0)
        summary = '%d message(s) in view' % in_view
        if notes:
            summary += ', %d system note(s)' % notes
        if in_view and first is not None and last is not None:
            try:
                summary += ', %s - %s' % (controller._rangeStamp(first),
                                          controller._rangeStamp(last))
            except Exception:
                summary += ', %s - %s' % (first, last)
        return summary

    @objc.python_method
    def contactNameFor(self, viewer):
        """The name to show for a conversation, as the address book has it now.

        Falls back to whatever the viewer was opened with, and finally to
        the address itself -- an edit that clears the display name should
        leave the URI showing, not an empty header.
        """
        uri = str(getattr(viewer, 'remote_uri', '') or '')
        try:
            from SMSWindowManager import SMSWindowManager
            # Looking, not filing: this runs every time the header is drawn,
            # and the fallbacks below already cover an address the address
            # book has never heard of.
            contact = SMSWindowManager().getContact(uri, create=False)
        except Exception:
            contact = None
        name = getattr(contact, 'name', None) if contact is not None else None
        if name or getattr(viewer, 'display_name', ''):
            name = str(name or viewer.display_name)
            # Discovery labels a Bonjour neighbour "Name (computer)". The
            # computer is on the line below now, so carrying it here says it
            # twice in two lines and spends the title's width on the half
            # that is already answered.
            if getattr(viewer, 'account', None) is BonjourAccount():
                try:
                    from ContactListModel import bonjour_display_name
                except Exception:
                    return name
                # The user's own name for this neighbour wins over the one
                # their machine announces, here as in the contact list.
                return bonjour_display_name(getattr(viewer, 'instance_id', None), name) or name
            return name
        # Last resort. Through the viewer so a Bonjour conversation falls
        # back to its instance id rather than to a link-local address that
        # has already changed, or to the loopback placeholder a
        # conversation restored from history carries.
        try:
            return str(viewer.display_remote_uri())
        except AttributeError:
            return uri

    @objc.python_method
    def refreshMangling(self):
        """Redraw everything the Mangle Contacts setting decides.

        The header is rewritten and every open transcript is relabelled in
        place; the contact list is reloaded by the window controller,
        which is what calls this.
        """
        from ContactMangler import invalidate
        invalidate()
        for viewer in list(self._viewers):
            controller = getattr(viewer, 'chatViewController', None)
            if controller is None:
                continue
            try:
                controller.refreshSenderIdentities()
            except Exception as e:
                BlinkLogger().log_error('Cannot relabel a transcript: %s' % e)
        viewer = self._selected
        if viewer is None:
            return
        self.nameLabel.setStringValue_(self.displayNameFor(viewer))
        self._setInfoLine(viewer)
        self._loadAvatarFor(viewer)

    @objc.python_method
    def displayNameFor(self, viewer):
        """contactNameFor(), for the screen only.

        Kept apart from contactNameFor on purpose. That one's result is
        written back onto the viewer and stamped on outgoing history rows,
        so it must stay the real name; this one is what the header, the
        avatar and the menus draw, and is the only one the mangling may
        touch.
        """
        from ContactMangler import mangled_name
        name = self.contactNameFor(viewer)
        return mangled_name(name, uri=str(getattr(viewer, 'remote_uri', '') or ''))

    @objc.python_method
    def refreshContactDetails(self):
        """Re-read every open conversation's contact after an edit.

        The name is written back onto the viewer as well as into the
        header: it is what the viewer stamps on outgoing history rows and
        what the header will read again the next time this conversation is
        selected, so leaving it stale would put the old name back on the
        next click.
        """
        for viewer in list(self._viewers):
            try:
                name = self.contactNameFor(viewer)
                if str(getattr(viewer, 'display_name', '') or '') != name:
                    viewer.display_name = name
            except Exception as e:
                BlinkLogger().log_error('Cannot refresh a conversation name: %s' % e)

        viewer = self._selected
        if viewer is None:
            return
        self.nameLabel.setStringValue_(self.displayNameFor(viewer))
        self._setInfoLine(viewer)
        self._loadAvatarFor(viewer)

    @objc.python_method
    def viewerForURI(self, uri):
        """A conversation open in this pane with that address, or None.

        Canonical comparison, not a string one: the addresses reaching
        here come from contacts, notifications and history rows, with and
        without the sip: scheme and its parameters.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            canonical = SMSWindowManager()._canonical_uri
        except Exception:
            canonical = lambda value: str(value).lower().strip()
        key = canonical(uri)
        for viewer in self._viewers:
            if canonical(getattr(viewer, 'remote_uri', '')) == key:
                return viewer
        return None

    @objc.python_method
    def _infoTextFor(self, viewer):
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
            typing = manager.isComposingForURI(manager.conversationKeyFor(viewer))
        except Exception:
            typing = False
        if typing:
            return NSLocalizedString("is typing...", "Label")
        # The account is not in this string: it is the pill that follows it.
        # Asked of the viewer rather than read off remote_uri, because a
        # Bonjour neighbour is shown by instance id -- the address they are
        # answering on is a link-local one that changes between sessions,
        # and for a conversation restored from history it is a placeholder.
        try:
            return str(viewer.display_remote_uri())
        except AttributeError:
            return str(viewer.remote_uri)

    @objc.python_method
    def editPeerContact(self):
        """Open the other party's contact card, from their face in the header.

        The split is the one the contact list's own menu makes: a contact
        of ours opens in Blink's editor, one that lives in the system
        address book opens there, and anything else -- a Bonjour
        neighbour, an address seen only in this conversation -- is not an
        edit at all but an add, with the panel already filled in. Doing
        nothing for an address nobody has named yet would make the face
        look broken exactly where it is most worth clicking.
        """
        viewer = self._selected
        if viewer is None:
            return                      # an empty pane; there is nobody to edit
        uri = str(getattr(viewer, 'remote_uri', '') or '')
        owner = self._owner
        if not uri or owner is None:
            BlinkLogger().log_debug('No address behind the avatar to open a card for')
            return
        name = self.contactNameFor(viewer)
        try:
            contact = owner.getFirstContactMatchingURI(uri)
        except Exception as e:
            BlinkLogger().log_error('Cannot look %s up in the address book: %s' % (uri, e))
            return
        try:
            from ContactListModel import BlinkPresenceContact, SystemAddressBookBlinkContact
        except Exception as e:
            BlinkLogger().log_error('Cannot reach the contact model: %s' % e)
            return
        try:
            if isinstance(contact, (BlinkPresenceContact, SystemAddressBookBlinkContact)):
                BlinkLogger().log_info('Opening the contact card for %s' % uri)
                owner.model.editContact(contact)
            else:
                BlinkLogger().log_info('%s is not in the address book; offering to add it'
                                       % uri)
                owner.addContact(uris=[(uri, 'sip')], name=name or None)
        except Exception as e:
            BlinkLogger().log_error('Cannot open the contact card for %s: %s' % (uri, e))
            return
        # Both panels are modal, and either can have renamed the person or
        # given them a photograph. The header is showing the old one until
        # it is asked again.
        try:
            self.nameLabel.setStringValue_(self.contactNameFor(viewer))
            self._loadAvatarFor(viewer)
        except Exception as e:
            BlinkLogger().log_error('Cannot refresh the header after editing %s: %s'
                                    % (uri, e))

    @objc.python_method
    def _loadAvatarFor(self, viewer, name=None):
        """The same avatar the contact list draws, at the same size.

        Name as well as path: with no photograph the header shows the
        contact's initials on their own colour, which is what the row they
        clicked to get here shows and what mobile shows.
        """
        from MessageHost import load_trace_tick, load_trace_bucket
        from ContactMangler import mangled_name
        if name is None:
            name = self.contactNameFor(viewer)
        name = mangled_name(name, uri=str(getattr(viewer, 'remote_uri', '') or ''))
        try:
            _t = load_trace_tick()
            path = self._owner.iconPathForURI(str(viewer.remote_uri))
            load_trace_bucket('-- icon path', _t)
            _t = load_trace_tick()
            self.avatarView.setAvatarPath(path, name)
            load_trace_bucket('-- set avatar', _t)
        except Exception as e:
            BlinkLogger().log_error('Cannot load the conversation avatar: %s' % e)
            self.avatarView.setAvatar(None, '')

    # -- visibility (drives read receipts and the contact badge) ----------

    @objc.python_method
    def isConversationVisible(self, viewer):
        """Main window key AND drawer open AND showing messages AND selected."""
        if viewer is None or viewer is not self._selected:
            return False
        try:
            return bool(self._owner.isMessagesPaneVisible() and self._owner.window().isKeyWindow())
        except Exception:
            return False

    @objc.python_method
    def conversationBecameVisible(self, viewer):
        if viewer is None:
            return
        self._unread.pop(viewer, None)
        self._clearUnread(viewer)
        try:
            viewer.not_read_queue_start()
        except Exception:
            pass

    @objc.python_method
    def _clearUnread(self, viewer):
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
            # The transcript shows what every address of the contact sent, so
            # looking at it reads them all, not only the one it is sent to now.
            current = manager._canonical_uri(manager.conversationKeyFor(viewer))
            others = []
            if viewer.instance_id is None:
                others = [key for key, count in list(manager.unread_counts.items())
                          if count > 0 and key != current and manager.isAddressOfViewersContact(viewer, key)]
            if others:
                manager.markConversationsRead(others)
            # The key the badge and the rows are filed under, which for a
            # Bonjour neighbour is their instance id rather than the
            # link-local address the viewer holds. Clearing by the address
            # marked nothing read and popped nothing off the counter, so the
            # badge stayed on the row however often it was opened.
            cleared = manager.clearUnreadMessages(manager.conversationKeyFor(viewer))
        except Exception as e:
            BlinkLogger().log_error('Cannot clear unread for %s: %s' % (viewer, e))
            return
        if not cleared:
            return
        # There were unread messages and the user has just looked at them, so
        # the account's other devices should stop showing a badge for this
        # conversation. Only on a real transition: announcing every time a
        # conversation comes into view would be a message per click.
        try:
            viewer.announce_conversation_read()
        except Exception as e:
            BlinkLogger().log_error('Cannot announce the read conversation %s: %s'
                                    % (viewer, e))

    @objc.python_method
    def visibilityChanged(self):
        """Called by the owner on window key / drawer open / view swap."""
        if self.isConversationVisible(self._selected):
            self.conversationBecameVisible(self._selected)
        elif self._selected is not None:
            try:
                self._selected.not_read_queue_stop()
            except Exception:
                pass
