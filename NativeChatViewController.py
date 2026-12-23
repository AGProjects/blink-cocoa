# Copyright (C) 2009-2026 AG Projects. See LICENSE for details.
#

"""The transcript renderer: a column of native message bubbles.

Subclasses ChatViewController, which holds everything unrelated to drawing --
the typing timers, the scroll-back-in-time state machine, transcript search,
the encryption-ended banner -- and implements the renderer contract declared
at the foot of that class.

The seam: no viewer imports its renderer, each only holds the
`chatViewController` outlet wired by its nib. MessageView.xib (SIP messages),
ChatView.xib (MSRP chat and conferences) and HistoryViewer.xib all wire an
NSScrollView wrapping a MessageListView plus an instance of this class.

Location bubbles draw a real map, panned and zoomed in place, from tiles
MapTileCache keeps on disc -- the arithmetic ChatView.html used for its
fixed 300x200 viewport, generalised to whatever size the bubble gets.
"""

import calendar
import math
import os
import shutil
import datetime
import time
import uuid

from AppKit import (NSAlert,
                    NSButton,
                    NSColor,
                    NSPopUpButton,
                    NSFilenamesPboardType,
                    NSMenu,
                    NSMenuItem,
                    NSFont,
                    NSFontAttributeName,
                    NSForegroundColorAttributeName,
                    NSOpenPanel,
                    NSTextDidChangeNotification,
                    NSViewBoundsDidChangeNotification,
                    NSViewFrameDidChangeNotification,
                    NSViewMaxXMargin,
                    NSViewMaxYMargin,
                    NSViewMinXMargin,
                    NSViewMinYMargin,
                    NSView,
                    NSViewWidthSizable)
from Foundation import (NSArray, NSAttributedString, NSIntersectsRect,
                        NSLocalizedString, NSMakeRect, NSNotFound, NSPoint,
                        NSUserDefaults,
                        NSNotificationCenter, NSRunLoop, NSRunLoopCommonModes,
                        NSTask, NSTaskDidTerminateNotification,
                        NSTimer, NSURL, NSWorkspace)

import objc

from sipsimple.util import ISOTimestamp

from AudioPlayback import (AudioPlayback, derive_peaks, derived_peaks,
                           envelope_peaks, has_peaks)
from AudioRecorder import AudioRecorder, request_microphone
from VideoPlayback import (VideoPlayback, poster_image, movie_duration,
                           is_playable, forget_movie)
from AudioRecorderView import (AudioRecorderView, BLINK_SECONDS,
                               RECORDER_BAR_HEIGHT)
from BlinkLogger import BlinkLogger
from resources import ApplicationData
from MessageHost import (location_summary, file_transfer_category,
                         file_transfer_summary, merge_transfer_error,
                         file_transfer_envelope,
                         quote_digest, transfer_error_note, MESSAGE_CATEGORIES,
                         load_trace_tick, load_trace_bucket)
from MessageHost import (call_summary, dominant_media, merge_call_records,
                         this_device_id)

# distinct from any real sender, including None (outgoing messages pass
# sender=None, so a None initial value made the first one look grouped)
_UNSET = object()

# Which grab the menu item is asking for. Carried on the item as a tag
# rather than split into two actions, the way the chat window's Grab menu
# has always done it -- there is one screencapture here, and only its
# first argument differs.
GRAB_WINDOW = 1
GRAB_AREA = 2

# Filters whose result is a set of pictures rather than a conversation. A
# column of bubbles wastes most of the window for those, so they are laid
# out as tiles instead -- the wall of thumbnails the user came to look at.
# Movies are one of them: a poster is a picture, and the ones with no
# poster yet are the reason the grid has a Download all.
GRID_CATEGORIES = ('image', 'location', 'video')
# The width a grid opens at before anyone chooses one.
GRID_COLUMNS = 3
# How much air a grid puts between its cells. A wall of photographs is one
# surface and is drawn as one -- two points, a hairline; a grid of location
# bubbles is a set of separate things, each with its own header, caption and
# rounded frame, and pushed together they read as one broken bubble. This
# is the whole gap now -- the bubble no longer insets itself inside its
# cell as well, which is what made twelve read as twenty.
GRID_SPACING_TILES = 2.0
GRID_SPACING_BUBBLES = 8.0
# The categories whose cells are whole bubbles rather than bare pictures.
GRID_BUBBLE_CATEGORIES = ('location',)
# What the picker above the grid offers. Two is a pair of big pictures, six
# is a contact sheet; past that a tile is too small to recognise a face in
# at the width a conversation pane actually gets.
GRID_COLUMN_CHOICES = (2, 3, 4, 5, 6)
GRID_COLUMNS_KEY = 'MessageGridColumns'

# The action bar that floats under the grid while pictures are ticked: how
# tall it is, the air inside its ends, between its controls, and between it
# and the bottom of the transcript.
SELECTION_BAR_H      = 30.0
SELECTION_BAR_PAD    = 12.0
SELECTION_BAR_GAP    = 8.0
SELECTION_BAR_BOTTOM = 14.0
# How many conversations the Forward menu offers before it stops being a
# menu and starts being the contact list.
FORWARD_RECENTS      = 12


class BlinkSelectionActionBar(NSView):
    """The floating selection bar's backing view.

    Its colours are set in updateLayer, not once at install: a CGColor is a
    snapshot of a dynamic NSColor in whatever appearance was current when it
    was asked for, so a bar built under one appearance keeps that one's
    colours after the window changes. AppKit calls updateLayer with the
    view's own effective appearance current, and again whenever it changes.

    The fill is controlBackgroundColor, not windowBackgroundColor: the
    latter is the very grey the pane is drawn in, and in Light mode the bar
    melted into it. A soft shadow lifts it off pictures of any colour.
    """

    def wantsUpdateLayer(self):
        return True

    def isOpaque(self):
        return False

    def updateLayer(self):
        layer = self.layer()
        if layer is None:
            return
        try:
            layer.setCornerRadius_(SELECTION_BAR_H / 2.0)
            layer.setBackgroundColor_(NSColor.controlBackgroundColor().CGColor())
            layer.setBorderColor_(NSColor.separatorColor().CGColor())
            layer.setBorderWidth_(1.0)
            layer.setShadowColor_(NSColor.shadowColor().CGColor())
            layer.setShadowOpacity_(0.18)
            layer.setShadowRadius_(6.0)
            layer.setShadowOffset_((0.0, -1.0))
        except Exception as e:
            BlinkLogger().log_debug('Cannot colour the selection bar: %s' % e)

    def viewDidChangeEffectiveAppearance(self):
        self.setNeedsDisplay_(True)


def grid_spacing_for(category):
    """The gap between cells, which depends on what a cell IS."""
    return (GRID_SPACING_BUBBLES if category in GRID_BUBBLE_CATEGORIES
            else GRID_SPACING_TILES)


def preferred_grid_columns():
    """How many tiles across the grid draws, as the user last chose.

    In NSUserDefaults rather than in the account settings, for the same
    reason the transcript's font size is (MessageBubbleView.FONT_SIZE_KEY):
    it is a property of this screen and this pair of eyes, not of the
    conversation or the account, and it should not travel between them.
    """
    try:
        stored = int(NSUserDefaults.standardUserDefaults().integerForKey_(GRID_COLUMNS_KEY))
    except Exception:
        stored = 0
    # 0 is what a key that was never written reads back as, and anything
    # outside the offered set is a value from some other build.
    return stored if stored in GRID_COLUMN_CHOICES else GRID_COLUMNS


def set_preferred_grid_columns(columns):
    try:
        NSUserDefaults.standardUserDefaults().setInteger_forKey_(int(columns), GRID_COLUMNS_KEY)
    except Exception as e:
        BlinkLogger().log_error('Cannot remember the grid width: %s' % e)

# The paperclip beside the composer.
ATTACH_GLYPH = chr(128206)
ATTACH_BUTTON_SIZE = 24.0
ATTACH_BUTTON_GAP = 4.0
# How far below the composer's top edge the paperclip sits, so its glyph is
# optically level with the first line of text rather than with the frame.
ATTACH_BUTTON_TOP_INSET = 1.0
# The clip lives on the right, under the smiley, when the composer is tall
# enough to stack the two; in a one-line composer it sits beside it.
ATTACH_UNDER_SMILEY_GAP = 2.0
# What the composer leaves at its left now that nothing sits there.
COMPOSER_LEFT_INSET = 4.0
# The microphone at the right of the composer, opposite the paperclip --
# where Telegram, WhatsApp and Sylk Mobile all put it. Right rather than
# left because it is the one control that ACTS on press: send lives on
# that side of an input bar and recording is the first half of sending.
MIC_GLYPH = chr(127908)
RECORD_BUTTON_SIZE = 24.0
RECORD_BUTTON_GAP = 4.0
RECORD_BUTTON_TOP_INSET = 1.0
# The smiley, immediately left of the microphone and inside the field
# with it. It used to be the nib's NSPopUpButton, parked in the strip of
# row to the RIGHT of the composer -- outside the bar it belongs to, and
# a different kind of control from the two glyphs at either end of it.
SMILEY_GLYPH = chr(128578)
SMILEY_BUTTON_SIZE = 24.0
SMILEY_BUTTON_GAP = 4.0
SMILEY_BUTTON_TOP_INSET = 1.0
# What the composer leaves at its right once the nib's popup is out of
# the way: a margin, rather than the 45 points that button occupied.
COMPOSER_RIGHT_INSET = 4.0
# How often the recording bar is repainted: the level strip is following
# a voice, and anything slower than this reads as laggy rather than live.
# The same timer drives the preview's playhead once the take has stopped.
RECORDER_TICK_SECONDS = 0.05
# NSFocusRingTypeNone. Imported defensively rather than by name in the
# AppKit block above: a constant PyObjC does not export would raise on
# import, and this module failing to import is the whole message pane
# failing to load over a cosmetic detail.
try:
    from AppKit import NSFocusRingTypeNone
except ImportError:
    NSFocusRingTypeNone = 1
# How long a revealed original stays highlighted after a quote is clicked.
REVEAL_FLASH_SECONDS = 1.6
# How often the playing bubble's bar and clock are refreshed. Ten a second
# is smooth without being a redraw storm; the bubble itself declines to
# repaint when nothing has actually moved.
AUDIO_TICK_SECONDS = 0.1


def _epoch_seconds(value):
    """A tick's timestamp as unix seconds, or None.

    Devices stamp their positions with whatever they have to hand: an ISO
    string, seconds, or milliseconds. None of the three is worth failing
    over, and none is worth guessing at either.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        return seconds / 1000.0 if seconds > 1e11 else seconds
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return calendar.timegm(ISOTimestamp(text).utctimetuple())
    except Exception:
        pass
    try:
        seconds = float(text)
    except ValueError:
        return None
    return seconds / 1000.0 if seconds > 1e11 else seconds


def _duration_label(seconds):
    """A span in the largest unit that still reads as a number."""
    try:
        seconds = int(round(float(seconds)))
    except (TypeError, ValueError):
        return '-'
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return '%ds' % seconds
    if seconds < 3600:
        return '%dm%02ds' % (seconds // 60, seconds % 60)
    return '%dh%02dm' % (seconds // 3600, (seconds % 3600) // 60)


def _haversine(lat1, lon1, lat2, lon2):
    """Metres between two coordinates, on a sphere.

    Good to a fraction of a percent at the distances a location share
    covers, and it needs nothing but the standard library.
    """
    try:
        radius = 6371008.8
        phi1, phi2 = math.radians(float(lat1)), math.radians(float(lat2))
        d_phi = phi2 - phi1
        d_lambda = math.radians(float(lon2) - float(lon1))
        a = (math.sin(d_phi / 2.0) ** 2
             + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2)
        return 2.0 * radius * math.asin(min(1.0, math.sqrt(a)))
    except (TypeError, ValueError):
        return 0.0
from ChatViewController import (ChatViewController, ChatMessageObject,
                                pasteboard_attachments, pasteboard_can_attach)
from MessageBubbleView import MessageBubbleView, _url_re, plain_text, transcript_font_size
from FileTransferCache import (FileTransferCache, display_name, tile_pixels,
                               envelope as transfer_envelope,
                               is_encrypted, is_pdf_transfer, AUTO_VIDEO_MAX_AGE_DAYS,
                               MAX_AUTO_IMAGE_BYTES, MAX_AUTO_VIDEO_BYTES,
                               MAX_AUTO_PDF_BYTES)
from sipsimple.threading.green import run_in_green_thread
from util import run_in_gui_thread, wait_for_thread, window_corner_inset


class NativeChatViewController(ChatViewController):

    # the MessageListView inside outputView (an NSScrollView)
    messageListView = objc.IBOutlet()
    # the content-type filter strip above the search field
    messageFilterControl = objc.IBOutlet()
    message_filter = None          # None = everything
    # a remark about the history itself ("there are no previous messages"),
    # shown next to the loaded range rather than instead of it
    history_note = ''
    # While searching: what the label says instead of the loaded range
    # ("12 messages contain ..., on 3 days"), and the ids of the hits
    search_summary = ''
    search_hits = frozenset()
    # Whether the conversation has anything older than what is drawn. True
    # until a probe says otherwise: offering to fetch more and finding none
    # is a smaller fault than hiding messages that are there.
    _more_history = True
    _filter_keys = (None,)
    _filter_rebuild_pending = False
    _month_dividers_pending = False
    _vanished_sweep_pending = False
    # The tile-count picker beside the filter chips, and the right margin the
    # nib gave the chips before it was there.
    _columns_control = None
    _download_all_button = None
    _filter_right_inset = None
    # What the grid's checkboxes have ticked, in the order they were
    # ticked, and the last plain tick -- which is what a shift-click
    # extends from. Replaced per instance on first use: a list left at
    # class level would be one selection shared by every conversation open.
    _selection = None
    _selection_anchor = None
    # The action bar that floats under the grid while pictures are ticked,
    # and what is in it. Deliberately NOT in the filter row above: that row
    # is how a selection is made -- the chips, the width picker -- and an
    # action that destroys or forwards has no business sharing a strip with
    # the controls used to set it up.
    _selection_bar = None
    _selection_label = None
    _forward_button = None
    _delete_selection_button = None
    _clear_selection_button = None
    # msgid -> (filename, reason) for transfers the server answered 404 for,
    # waiting for the sweep that removes them. Per instance, never shared:
    # replaced with a fresh dict on the first use in each conversation.
    _vanished_transfers = None
    _media_fetch_pending = False
    # This device's id, resolved on first use and kept. A class default as
    # well as an instance one: every call bubble asks for it, and a
    # transcript that has not run awakeFromNib yet must not answer with an
    # AttributeError from inside a draw.
    _call_device_id = _UNSET
    _history_chrome_pending = False
    # The vertical geometry of the strip above the transcript, as the nib
    # drew it: rows of widgets, top down, each with the gap below it, plus
    # the container height the measurements were taken against. Captured
    # once, before anything here has moved a row, and used to collapse the
    # rows that are hidden instead of leaving their space reserved.
    _chrome_rows = None
    # A control of the message pane shown left of the search field (its calendar)
    _chrome_accessory = None
    _search_left = None
    _chrome_ref_height = None
    _chrome_output_inset = None
    _chrome_applied = None
    # The loaded-range sentence last written above the transcript, so the same
    # one is not logged twice.
    _history_chrome_text = ''
    # The strip's visible state as last logged: which widgets show, which
    # the transcript covers, and why. Logged on change only.
    _history_chrome_state = None
    # Set the first time the USER scrolls up in this conversation. The
    # "hold up-scrolling" hint is an answer to that gesture; offered before
    # it, over a transcript nobody has moved, it is noise on every open.
    _user_scrolled_up = False
    _attach_button = None
    _record_button = None
    _smiley_button = None
    # How far the composer's right edge sits from the row's, as the nib
    # drew it. Captured once, before anything here has moved the field:
    # the row has another control out at that edge and a composer widened
    # to the row would slide under it. The field is widthSizable, so this
    # inset survives every resize and only has to be read once.
    _composer_right_inset = None
    _watching_composer = False
    _laying_out_composer = False
    # The last thing the composer layout declined to do, so a gate that
    # closes on every pass says so once instead of on every redraw.
    _composer_note = None
    _composer_read_only = False

    # The grab in flight: the task, where it is writing, and the window
    # that was pushed out of its way.
    _grab_task = None
    _grab_path = None
    _grab_window = None

    # Which conversation currently owns the recorder. There is one
    # microphone and one AudioRecorder behind it, so pressing record in a
    # second conversation has to take the take away from the first
    # explicitly -- left to itself the first one keeps a bar on screen
    # and a timer running against a recorder that is now somebody
    # else's, and its stop key ends THEIR sentence.
    _active_recorder = None
    _recorder_bar = None
    _recorder_timer = None
    _recorder_blink_at = 0.0
    _recorder_blink = True
    _audio_timer = None
    _audio_logged = None
    _progress_timer = None

    # -- lifecycle ---------------------------------------------------------

    def awakeFromNib(self):
        # Deliberately does NOT call super: the base sets up only the
        # composer, and the transcript side of the wiring is all here.
        # The tab switcher shows a per-tab spinner; the centred connecting
        # spinner and its label are not used.
        for view in (self.loadingProgressIndicator, self.loadingTextIndicator):
            if view is not None:
                view.setHidden_(True)
        self.messageQueue = []
        self.rendered_messages = []
        self._last_sender_key = _UNSET
        self._sender_identities = {}

        if self.inputText:
            self.inputText.registerForDraggedTypes_(NSArray.arrayWithObject_(NSFilenamesPboardType))
            self.inputText.setOwner(self)
            self.applyComposerFontSize()
            self._installComposerButtons()
            NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
                self, "textDidChange:", NSTextDidChangeNotification, self.inputText)

        if self.messageListView is not None:
            self.messageListView.setupDefaults()

        self._suppressFocusRing(self.searchMessagesBox)

        self.updateHistoryChrome()
        self.rebuildMessageFilter()

        scrollview = self.outputView
        if scrollview is not None and hasattr(scrollview, 'contentView'):
            clipview = scrollview.contentView()
            clipview.setPostsBoundsChangedNotifications_(True)
            NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
                self, "boundsDidChange:", NSViewBoundsDidChangeNotification, clipview)

    @objc.python_method
    def _suppressFocusRing(self, field):
        """Take the focus ring off a search field.

        The ring is AppKit's default answer to "which control has the
        keyboard", and on a rounded search field sitting inside the
        transcript's own chrome it reads as a second, brighter border
        around a control that already has one. The field still takes
        focus and still shows a caret -- only the halo goes.

        Set on the cell as well as the view: NSSearchField draws through
        its cell, and a cell left at NSFocusRingTypeDefault puts the ring
        back regardless of what the view was told.
        """
        if field is None:
            return
        try:
            field.setFocusRingType_(NSFocusRingTypeNone)
        except Exception as e:
            BlinkLogger().log_debug('Cannot set the focus ring type: %s' % e)
        try:
            cell = field.cell()
            if cell is not None:
                cell.setFocusRingType_(NSFocusRingTypeNone)
        except Exception as e:
            BlinkLogger().log_debug('Cannot set the cell focus ring type: %s' % e)

    @objc.python_method
    def applyComposerFontSize(self, size=None):
        """Draw the composer at the size the transcript is drawn at.

        The nib sets no font on the field at all, which left it at
        AppKit's 12pt user font -- smaller than the bubbles above it and
        smaller than anything else in the window. Tying it to the
        transcript size instead means you write at the size you read, and
        the A-/A+ pair in the header becomes one control over the whole
        conversation rather than over half of it.

        The typing attributes are set as well as the font: setFont_ takes
        care of the text that is there, and the caret keeps whatever it
        was given last, so a composer emptied and refilled (an edit, a
        cancelled edit) would otherwise come back at the old size.
        """
        if self.inputText is None:
            return
        try:
            font = NSFont.systemFontOfSize_(float(size if size is not None
                                                  else transcript_font_size()))
            self.inputText.setFont_(font)
            attributes = dict(self.inputText.typingAttributes() or {})
            attributes[NSFontAttributeName] = font
            self.inputText.setTypingAttributes_(attributes)
        except Exception as e:
            BlinkLogger().log_error('Cannot set the composer font: %s' % e)

    @objc.python_method
    def _installAttachButton(self):
        """A paperclip at the right of the composer, under the smiley.

        Built here rather than in the nib because it has to take its place
        from the field it sits beside: the composer is laid out with a fixed
        frame, so the button is put at the left edge and the field is moved
        over by exactly as much, whatever width the nib gave it.
        """
        if self._attach_button is not None:
            return
        try:
            scrollview = self.inputText.enclosingScrollView()
            row = scrollview.superview() if scrollview is not None else None
            if row is None:
                return

            frame = scrollview.frame()
            width = ATTACH_BUTTON_SIZE + ATTACH_BUTTON_GAP
            if frame.size.width <= width * 2:
                # Too narrow to steal room from -- a view mid-layout, not
                # a narrow composer. Retried on the next frame change.
                self._noteComposer('no clip yet, the composer is %.0fx%.0f'
                                   % (frame.size.width, frame.size.height))
                return

            # _layoutComposerRow settles the real geometry; the frame
            # here only has to be the right size and roughly in place.
            button = NSButton.alloc().initWithFrame_(NSMakeRect(
                frame.origin.x + 2.0,
                frame.origin.y,
                ATTACH_BUTTON_SIZE, ATTACH_BUTTON_SIZE))
            button.setBordered_(False)
            button.setAttributedTitle_(
                NSAttributedString.alloc().initWithString_attributes_(
                    ATTACH_GLYPH,
                    {NSFontAttributeName: NSFont.systemFontOfSize_(15.0),
                     NSForegroundColorAttributeName: NSColor.secondaryLabelColor()}))
            button.setToolTip_(NSLocalizedString("Attach something", "Tooltip"))
            button.setTarget_(self)
            button.setAction_('showAttachMenu:')
            # Pinned to the TOP of the composer, not to its middle. The row
            # grows downward as the message wraps onto more lines, and a
            # button held at the centre -- or left to the default springs,
            # which hold the distance to the BOTTOM edge -- slid away from
            # the first line of text and ended up sitting at the foot of a
            # tall composer.
            if row.isFlipped():
                button.setAutoresizingMask_(NSViewMaxYMargin | NSViewMinXMargin)
            else:
                button.setAutoresizingMask_(NSViewMinYMargin | NSViewMinXMargin)
            row.addSubview_(button)
            self._attach_button = button
            self._layoutComposerRow()
        except Exception as e:
            BlinkLogger().log_error('Cannot add the attach button: %s' % e)

    @objc.python_method
    def _watchComposerFrame(self):
        """Follow the composer's frame from the moment there is one.

        Registered on its own rather than as a side effect of installing
        a button, which is how it used to happen and which left a hole
        the width of the whole feature: the first time a conversation is
        shown, its container can still have no size, so every install
        declines -- and nothing was listening when the pane finally gave
        the composer a width. The buttons then appeared on the NEXT
        contact, because switching contacts calls ensureAttachButton
        again against a view that is by then a real size.

        The springs keep the buttons in place while the row resizes
        itself, but the composer is also re-framed outright -- by the
        pane, and as the text grows onto another line -- and that does
        not go through them.
        """
        if self._watching_composer:
            return
        try:
            scrollview = self.inputText.enclosingScrollView() if self.inputText else None
            if scrollview is None:
                return
            centre = NSNotificationCenter.defaultCenter()
            # Two views, because the resize arrives by two different
            # routes. The pane re-frames the conversation's whole content
            # view outright, and the composer inside it follows on its
            # springs -- but a spring-driven resize is not the only way
            # the field changes size, and neither notification is
            # guaranteed to be the one that arrives. Watching both costs
            # a second observer and removes the guesswork.
            for view, name in ((scrollview, 'composer'), (self.view, 'content view')):
                if view is None:
                    continue
                view.setPostsFrameChangedNotifications_(True)
                centre.addObserver_selector_name_object_(
                    self, "composerFrameDidChange:",
                    NSViewFrameDidChangeNotification, view)
            self._watching_composer = True
            BlinkLogger().log_debug('Composer row: following the composer and the content view')
        except Exception as e:
            BlinkLogger().log_error('Cannot follow the composer: %s' % e)

    def composerFrameDidChange_(self, notification):
        # Installs again as well as laying out: an install that declined
        # because the composer had no width yet has to be retried the
        # moment it has one, and every installer returns immediately once
        # its button exists.
        self._installComposerButtons()

    @objc.python_method
    def ensureAttachButton(self):
        """Re-assert the composer row. Called when this viewer is shown.

        A conversation's view is built by the nib, added to the pane
        HIDDEN, and only then resized to the pane's bounds -- which, while
        the pane is still being put together, can be nothing at all. The
        button was placed once at install time against whatever frame the
        composer had then, so a resize to a zero-height container put it
        above the row where it was clipped away, and the springs politely
        kept it there. Hence "the attach button vanishes when contacts are
        changed". Re-asserting on show costs nothing and cannot be wrong.
        """
        self._installComposerButtons()
        self._layoutComposerRow()
        # The bar is placed against the transcript's frame, and the pane
        # re-frames that on every show and every resize.
        self._layoutSelectionBar()

    @objc.python_method
    def _installComposerButtons(self):
        """Everything that floats inside the composer, in one place.

        Ordered: the nib's smiley popup is retired first, because that is
        what decides how much room there is at the right, and every
        button placed afterwards is placed against it.
        """
        self._watchComposerFrame()
        self._retireNibSmileyButton()
        self._installAttachButton()
        if self._hasSmileyPicker():
            self._installSmileyButton()
        self._installRecordButton()
        self._noteComposer(
            'clip=%s smiley=%s mic=%s picker=%s watching=%s inset=%s'
            % (self._attach_button is not None,
               self._smiley_button is not None,
               self._record_button is not None,
               self._hasSmileyPicker(), self._watching_composer,
               self._composer_right_inset))
        # Once more with all of them in hand: each installer lays the row
        # out before it returns its button, so the last one ran against a
        # row that did not have itself in it yet.
        self._layoutComposerRow()
        self._applyComposerReadOnly()

    @objc.python_method
    def setComposerReadOnly(self, read_only, reason=None):
        """Keep the transcript, take the composer away (a conference room:
        it is joined over MSRP, not written to from here)."""
        read_only = bool(read_only)
        if read_only == self._composer_read_only:
            return
        self._composer_read_only = read_only
        self._composer_read_only_reason = reason
        self._applyComposerReadOnly()

    @objc.python_method
    def _applyComposerReadOnly(self):
        read_only = self._composer_read_only
        try:
            if self.inputText is not None:
                if read_only:
                    self.inputText.setString_('')
                self.inputText.setEditable_(not read_only)
                self.inputText.setSelectable_(not read_only)
                self.inputText.setToolTip_(getattr(self, '_composer_read_only_reason', None) if read_only else None)
            for button in (self._attach_button, self._smiley_button, self._record_button):
                if button is not None:
                    button.setEnabled_(not read_only)
        except Exception as e:
            BlinkLogger().log_error('Cannot change the composer state: %s' % e)

    @objc.python_method
    def _noteComposer(self, message):
        """Say why the composer row is as it is, once per reason.

        The buttons not being there has half a dozen possible causes --
        a view with no size yet, a delegate that cannot send files, an
        install that declined, a layout that returned early -- and they
        are indistinguishable from the outside. Each one says so here,
        and repeats only when the answer changes.
        """
        if message == self._composer_note:
            return
        self._composer_note = message
        BlinkLogger().log_info('Composer row: %s' % message)

    @objc.python_method
    def _hasSmileyPicker(self):
        """Whether this conversation can open the grid.

        This renderer is wired to three nibs. Only the messages pane's
        viewer has the picker; the MSRP chat controller still keeps its
        smileys on the nib's popup, and taking that away would leave it
        with none at all rather than with a nicer one.
        """
        return hasattr(self.delegate, 'showSmileyPicker')

    @objc.python_method
    def _retireNibSmileyButton(self):
        """Hide the NSPopUpButton the nib puts beside the composer.

        Hidden rather than removed: it is the viewer's outlet, and an
        outlet pointing at a view that has been torn out is a crash
        waiting for whichever line of the old code still reaches for it.
        With it gone from view the composer takes back the strip of row
        it was sitting in -- which is the other half of this, and why the
        right inset is fixed here rather than measured: the measurement
        exists to keep the composer clear of whatever the nib put at that
        edge, and this is what was there.

        Nothing happens at all for a viewer without the picker: its popup
        is still the only way it has to offer smileys.
        """
        if not self._hasSmileyPicker():
            return
        self._composer_right_inset = COMPOSER_RIGHT_INSET
        button = getattr(self.delegate, 'smileyButton', None)
        if button is None:
            return
        BlinkLogger().log_debug('The smiley popup is now a picker in the composer')
        try:
            button.setHidden_(True)
        except Exception as e:
            BlinkLogger().log_debug('Cannot hide the old smiley button: %s' % e)

    @objc.python_method
    def _installSmileyButton(self):
        """A smiley inside the composer, immediately left of the mic."""
        if self._smiley_button is not None:
            return
        self._smiley_button = self._floatingComposerButton(
            SMILEY_GLYPH, SMILEY_BUTTON_SIZE, 'showSmileys:',
            NSLocalizedString("Insert a smiley", "Tooltip"))

    @objc.python_method
    def _installRecordButton(self):
        """A microphone at the right of the composer, opposite the clip."""
        if self._record_button is not None:
            return
        self._record_button = self._floatingComposerButton(
            MIC_GLYPH, RECORD_BUTTON_SIZE, 'recordAudio:',
            NSLocalizedString("Record a voice message", "Tooltip"))

    @objc.python_method
    def _floatingComposerButton(self, glyph, size, action, tooltip):
        """One of the glyph keys that float inside the composer.

        Built here rather than in the nib for the reason the paperclip
        is: they take their places from the field they sit in, so the
        two ends of the composer stay symmetrical however wide the pane
        is dragged. _layoutComposerRow settles the real geometry; the
        frame here only has to be the right size and roughly in place.
        """
        try:
            scrollview = self.inputText.enclosingScrollView()
            row = scrollview.superview() if scrollview is not None else None
            if row is None:
                return None

            frame = scrollview.frame()
            if frame.size.width <= size * 6:
                self._noteComposer('no %s yet, the composer is %.0fx%.0f'
                                   % (glyph, frame.size.width, frame.size.height))
                return None                 # too narrow to steal room from

            button = NSButton.alloc().initWithFrame_(NSMakeRect(
                frame.origin.x + frame.size.width - size - 2.0,
                frame.origin.y, size, size))
            button.setBordered_(False)
            button.setAttributedTitle_(
                NSAttributedString.alloc().initWithString_attributes_(
                    glyph,
                    {NSFontAttributeName: NSFont.systemFontOfSize_(15.0),
                     NSForegroundColorAttributeName: NSColor.secondaryLabelColor()}))
            button.setToolTip_(tooltip)
            button.setTarget_(self)
            button.setAction_(action)
            # Pinned to the top RIGHT: the row grows downward as the
            # message wraps, and the right edge moves as the pane is
            # resized. NSViewMinXMargin is what holds a button against
            # that edge instead of leaving it behind at a fixed offset.
            if row.isFlipped():
                button.setAutoresizingMask_(NSViewMaxYMargin | NSViewMinXMargin)
            else:
                button.setAutoresizingMask_(NSViewMinYMargin | NSViewMinXMargin)
            row.addSubview_(button)
            self._layoutComposerRow()
            return button
        except Exception as e:
            BlinkLogger().log_error('Cannot add a composer button: %s' % e)
            return None

    @objc.python_method
    def _canRecord(self):
        """Whether this conversation has anywhere to send a recording.

        The same test the paperclip answers to: a voice note is a file
        transfer, so an account with no transfer service configured has
        no more use for a microphone than it has for a paperclip.
        """
        delegate = self.delegate
        if delegate is None:
            return False
        try:
            return bool(getattr(delegate, 'canSendFiles', lambda: False)())
        except Exception:
            return False

    @objc.python_method
    def _layoutComposerRow(self):
        """Keep the microphone, smiley and paperclip at the right of the
        composer -- the clip under the smiley when there is height for it --
        with the composer clear of all of them.

        All of it re-applied together rather than once at install: the row
        is re-framed by the pane, by the split view when the editing
        banner appears, and by the text growing, and only the last of
        those goes through the autoresizing springs.
        """
        if (self._attach_button is None and self._record_button is None
                and self._smiley_button is None):
            return
        if self._laying_out_composer:
            # Re-framing the field posts a frame change, which comes
            # straight back here. The second pass has nothing to do -- it
            # compares frames before touching any of them -- but it is
            # cheaper not to make it at all.
            return
        self._laying_out_composer = True
        try:
            scrollview = self.inputText.enclosingScrollView()
            row = scrollview.superview() if scrollview is not None else None
            if row is None:
                return

            # First, and before every guard below: a bar has to be
            # placed even in a composer too narrow or too new to divide
            # up, or a recording ends up behind the field it replaced.
            if self._recorder_bar is not None:
                self._layoutRecorderBar()

            field = scrollview.frame()
            row_frame = row.bounds()
            reserved = ATTACH_BUTTON_SIZE + ATTACH_BUTTON_GAP
            # A frame with no room in it is a view mid-layout, not a
            # narrow composer. Placing against it is what loses the
            # buttons.
            if field.size.height < ATTACH_BUTTON_SIZE or field.size.width <= reserved * 3:
                self._noteComposer('not placing anything, the composer is %.0fx%.0f'
                                   % (field.size.width, field.size.height))
                return

            def settle(button, wanted):
                if button.superview() is not row:
                    # The view was rebuilt underneath us; adopt it again
                    # rather than leaving an orphan the user cannot click.
                    row.addSubview_(button)
                current = button.frame()
                if (abs(current.origin.x - wanted.origin.x) > 0.5
                        or abs(current.origin.y - wanted.origin.y) > 0.5
                        or abs(current.size.width - wanted.size.width) > 0.5):
                    button.setFrame_(wanted)

            def top_for(size, inset):
                if row.isFlipped():
                    top = field.origin.y + inset
                else:
                    top = field.origin.y + field.size.height - size - inset
                # Never outside the row: a button drawn past the edge is
                # clipped, and clipped reads as gone.
                return min(max(top, row_frame.origin.y),
                           row_frame.origin.y
                           + max(row_frame.size.height - size, 0.0))

            if (self._composer_right_inset is None
                    and row_frame.size.width >= field.size.width):
                # Only against a row that actually contains the field. A
                # row still reporting no width is a view mid-layout, and
                # an inset measured from that one is zero for the life of
                # the conversation.
                self._composer_right_inset = max(
                    (row_frame.origin.x + row_frame.size.width)
                    - (field.origin.x + field.size.width), 0.0)
            if self._composer_right_inset is None:
                self._noteComposer(
                    'not placing anything, the row is %.0f wide and the '
                    'composer %.0f' % (row_frame.size.width, field.size.width))
                return

            left = row_frame.origin.x + 2.0
            right_edge = (row_frame.origin.x + row_frame.size.width
                          - self._composer_right_inset)
            recording = self._recorder_bar is not None

            # The right-hand keys, laid out from the edge inwards so
            # each one only has to know how much the ones outside it took.
            edge = right_edge
            record_room = 0.0
            if self._record_button is not None:
                # Hidden rather than removed when the account cannot send
                # files: the conversation can gain a transfer service
                # while its window is open, and a button that has to be
                # rebuilt to come back is a button that does not.
                wanted_hidden = recording or not self._canRecord()
                self._record_button.setHidden_(wanted_hidden)
                settle(self._record_button,
                       NSMakeRect(edge - RECORD_BUTTON_SIZE,
                                  top_for(RECORD_BUTTON_SIZE, RECORD_BUTTON_TOP_INSET),
                                  RECORD_BUTTON_SIZE, RECORD_BUTTON_SIZE))
                if not wanted_hidden:
                    record_room = RECORD_BUTTON_SIZE + RECORD_BUTTON_GAP
                    edge -= record_room

            smiley_room = 0.0
            if self._smiley_button is not None:
                self._smiley_button.setHidden_(recording)
                settle(self._smiley_button,
                       NSMakeRect(edge - SMILEY_BUTTON_SIZE,
                                  top_for(SMILEY_BUTTON_SIZE, SMILEY_BUTTON_TOP_INSET),
                                  SMILEY_BUTTON_SIZE, SMILEY_BUTTON_SIZE))
                if not recording:
                    smiley_room = SMILEY_BUTTON_SIZE + SMILEY_BUTTON_GAP

            # The clip: under the smiley when the composer has the height
            # for two keys, otherwise beside it (or where the smiley would
            # be, for a viewer without the picker). Same column as the
            # smiley, so stacking costs the text no extra width.
            attach_room = 0.0
            if self._attach_button is not None:
                self._attach_button.setHidden_(recording)
                stack_inset = (SMILEY_BUTTON_TOP_INSET + SMILEY_BUTTON_SIZE
                               + ATTACH_UNDER_SMILEY_GAP)
                can_stack = (self._smiley_button is not None
                             and field.size.height >= stack_inset + ATTACH_BUTTON_SIZE)
                if can_stack:
                    x = edge - SMILEY_BUTTON_SIZE
                    y = top_for(ATTACH_BUTTON_SIZE, stack_inset)
                else:
                    x = edge - smiley_room - ATTACH_BUTTON_SIZE
                    y = top_for(ATTACH_BUTTON_SIZE, ATTACH_BUTTON_TOP_INSET)
                    if not recording:
                        attach_room = ATTACH_BUTTON_SIZE + ATTACH_BUTTON_GAP
                settle(self._attach_button,
                       NSMakeRect(x, y, ATTACH_BUTTON_SIZE, ATTACH_BUTTON_SIZE))

            # And the composer starts at the left margin and stops before
            # the right-hand keys. Re-applied because a re-frame from
            # outside restores the nib's full width, which slides the
            # field back over them.
            # Plus Tahoe's corner: the composer is the lowest thing in the
            # window above the tab bar.
            wanted_x = (row_frame.origin.x + COMPOSER_LEFT_INSET
                        + window_corner_inset())
            wanted_w = (right_edge - record_room - smiley_room - attach_room) - wanted_x
            if wanted_w > reserved and (abs(field.origin.x - wanted_x) > 0.5
                                        or abs(field.size.width - wanted_w) > 0.5):
                scrollview.setFrame_(NSMakeRect(wanted_x, field.origin.y,
                                                wanted_w, field.size.height))

            # And again, now that the inset the bar sits against has been
            # measured. The early call above is what places a bar in a
            # composer this method is about to give up on; this one is
            # what places it correctly the first time it can be. It
            # compares frames before touching anything, so a pass that
            # got it right up there does nothing down here.
            if self._recorder_bar is not None:
                self._layoutRecorderBar()
        except Exception as e:
            BlinkLogger().log_error('Cannot place the composer buttons: %s' % e)
        finally:
            self._laying_out_composer = False

    @objc.IBAction
    def showAttachMenu_(self, sender):
        """The paperclip's menu: camera, screen, files, clipboard.

        Split in two by a separator, because the halves answer different
        questions. Above it, the two ways to make something that does not
        exist yet -- the camera and the screen. Below it, the two ways to
        send something that already does.

        Every one of them produces paths and hands them to
        confirmAndSendFiles, which is what puts the preview in front of
        the transfer. An item that cannot work right now is left visible
        and disabled with the reason in its tooltip: "greyed out and no
        explanation" is the version of this people report as broken.
        """
        delegate = self.delegate
        if delegate is None or not hasattr(delegate, 'sendFiles'):
            return

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        camera = menu.addItemWithTitle_action_keyEquivalent_(
            NSLocalizedString("Take Photo\u2026", "Menu item"),
            'attachFromCamera:', '')
        camera.setTarget_(self)
        reason = self._cameraUnavailableReason()
        if reason:
            camera.setEnabled_(False)
            camera.setToolTip_(reason)
            # In the log as well as the tooltip: a tooltip on a disabled
            # item is not somewhere anybody thinks to look, and "the
            # camera item is greyed out" is otherwise unanswerable.
            BlinkLogger().log_info('Camera item disabled: %s' % reason)

        # The chat window's toolbar has had these two since long before
        # there was a paperclip. Same two grabs, same screencapture, but
        # arriving in the preview instead of straight in the transfer --
        # which is also what puts a screenshot within reach of the crop.
        grabs = []
        for title, tag in ((NSLocalizedString("Grab a Window\u2026", "Menu item"),
                            GRAB_WINDOW),
                           (NSLocalizedString("Grab an Area\u2026", "Menu item"),
                            GRAB_AREA)):
            item = menu.addItemWithTitle_action_keyEquivalent_(
                title, 'attachFromScreen:', '')
            item.setTarget_(self)
            item.setTag_(tag)
            grabs.append(item)
        if self._grab_task is not None:
            # One at a time. A second screencapture launched over the
            # first is two cross-hairs on one screen, and the user only
            # gets to answer one of them.
            for item in grabs:
                item.setEnabled_(False)
                item.setToolTip_(NSLocalizedString(
                    "A grab is already waiting to be taken", "Tooltip"))

        menu.addItem_(NSMenuItem.separatorItem())

        choose = menu.addItemWithTitle_action_keyEquivalent_(
            NSLocalizedString("Choose Files\u2026", "Menu item"),
            'attachFiles:', '')
        choose.setTarget_(self)

        paste = menu.addItemWithTitle_action_keyEquivalent_(
            NSLocalizedString("Paste from Clipboard", "Menu item"),
            'attachFromClipboard:', '')
        paste.setTarget_(self)
        if not pasteboard_can_attach():
            paste.setEnabled_(False)
            paste.setToolTip_(NSLocalizedString(
                "The clipboard holds nothing that can be sent as a file",
                "Tooltip"))

        try:
            origin = NSPoint(0, sender.frame().size.height + 2.0)
            menu.popUpMenuPositioningItem_atLocation_inView_(None, origin, sender)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the attach menu: %s' % e)

    @objc.python_method
    def _cameraUnavailableReason(self):
        """Why the camera item cannot be used, or None.

        Imported here rather than at module scope so an AVFoundation that
        will not load costs one disabled menu item instead of a composer
        that will not build -- the same bargain the location menu makes
        with CoreLocation.
        """
        try:
            from CameraCapture import camera_unavailable_reason
        except Exception as e:
            BlinkLogger().log_info('Camera support is not available: %s' % e)
            return NSLocalizedString("This build has no camera support", "Label")
        try:
            return camera_unavailable_reason()
        except Exception as e:
            BlinkLogger().log_error('Cannot tell whether the camera is available: %s' % e)
            return NSLocalizedString("The camera is not available", "Label")

    @objc.IBAction
    def attachFromCamera_(self, sender):
        """Take a photograph, look at it, then send it."""
        delegate = self.delegate
        if delegate is None or not hasattr(delegate, 'sendFiles'):
            return
        try:
            from CameraCapture import capture_photo
        except Exception as e:
            BlinkLogger().log_error('Cannot load camera support: %s' % e)
            return
        try:
            path = capture_photo(self.attachmentPreviewParent())
        except Exception as e:
            BlinkLogger().log_error('Cannot take a photo: %s' % e)
            return
        if path:
            self.confirmAndSendFiles([path])

    # -- the screen ------------------------------------------------------
    #
    # Ported from the chat window's Grab toolbar item, which launched
    # /usr/sbin/screencapture and sent whatever came back. Two things
    # changed on the way over: the result goes through the preview like
    # every other attachment, and the grab is one at a time.
    #
    # Still asynchronous, still through the termination notification.
    # screencapture takes over the screen and waits for the user, and a
    # synchronous wait for it would be the application beachballing
    # underneath the very cross-hair it is waiting for.

    @objc.python_method
    def _grabDestination(self):
        """A file for the grab to land in, in the folder swept at launch."""
        folder = ApplicationData.get('.tmp_screenshots')
        if not os.path.exists(folder):
            os.mkdir(folder, 0o700)
        # Named for the recipient's benefit rather than ours: this is what
        # arrives at the other end, and "Screen 2026-08-28 at 14.05.11" is
        # a good deal kinder than a timestamp glued to an account id.
        stem = 'Screen %s' % time.strftime('%Y-%m-%d at %H.%M.%S')
        path = os.path.join(folder, '%s.png' % stem)
        index = 1
        while os.path.exists(path):
            path = os.path.join(folder, '%s (%d).png' % (stem, index))
            index += 1
        return path

    @objc.IBAction
    def attachFromScreen_(self, sender):
        """Grab a window or an area, and offer what comes back."""
        delegate = self.delegate
        if delegate is None or not hasattr(delegate, 'sendFiles'):
            return
        if self._grab_task is not None:
            return
        tag = sender.tag() if sender is not None else GRAB_AREA
        if tag == GRAB_WINDOW:
            argument = '-W'
        elif tag == GRAB_AREA:
            argument = '-s'
        else:
            return

        try:
            path = self._grabDestination()
        except Exception as e:
            BlinkLogger().log_error('Cannot make a place for the grab: %s' % e)
            return

        task = NSTask.alloc().init()
        task.setLaunchPath_('/usr/sbin/screencapture')
        task.setArguments_([argument, '-tpng', path])

        # Out of the way, and remembered so it can be brought back. The
        # conversation is usually the thing sitting on top of whatever the
        # user wants to grab.
        window = self.attachmentPreviewParent()
        self._grab_task = task
        self._grab_path = path
        self._grab_window = window
        NSNotificationCenter.defaultCenter().\
            addObserver_selector_name_object_(
                self, 'grabFinished:', NSTaskDidTerminateNotification, task)
        if window is not None:
            window.orderBack_(None)
        try:
            task.launch()
        except Exception as e:
            BlinkLogger().log_error('Cannot start the screen grab: %s' % e)
            NSNotificationCenter.defaultCenter().\
                removeObserver_name_object_(
                    self, NSTaskDidTerminateNotification, task)
            self._grab_task = None
            self._grab_path = None
            self._grab_window = None
            if window is not None:
                window.orderFront_(None)

    def grabFinished_(self, notification):
        """The grab is over. Says so, and gets off this thread."""
        task = notification.object()
        NSNotificationCenter.defaultCenter().removeObserver_name_object_(
            self, NSTaskDidTerminateNotification, task)
        try:
            status = task.terminationStatus()
        except Exception:
            status = 1
        # NSTask posts this from a thread of its own choosing, and what
        # happens next is a modal window. The rest runs where windows are
        # allowed to run.
        self._grabTaken(status)

    @objc.python_method
    @run_in_gui_thread
    def _grabTaken(self, status):
        """Bring the conversation back, and offer what was grabbed."""
        path = self._grab_path
        window = self._grab_window
        self._grab_task = None
        self._grab_path = None
        self._grab_window = None
        if window is not None:
            window.orderFront_(None)

        # Escape during a grab is a cancel, and a cancel is silent: it
        # leaves either no file or an empty one, and neither is something
        # to put a preview in front of.
        if status != 0 or not path or not os.path.exists(path):
            return
        try:
            if os.path.getsize(path) <= 0:
                os.unlink(path)
                return
        except OSError:
            return
        self.confirmAndSendFiles([path])

    @objc.IBAction
    def attachFromClipboard_(self, sender):
        """The same thing Cmd-V does, for people who do not know Cmd-V."""
        try:
            paths = pasteboard_attachments()
        except Exception as e:
            BlinkLogger().log_error('Cannot read the pasteboard: %s' % e)
            return
        if paths:
            self.confirmAndSendFiles(paths)

    @objc.IBAction
    def attachFiles_(self, sender):
        """Pick files and hand them to the conversation."""
        delegate = self.delegate
        if delegate is None or not hasattr(delegate, 'sendFiles'):
            return
        panel = NSOpenPanel.openPanel()
        panel.setTitle_(NSLocalizedString("Send Files", "Window title"))
        panel.setPrompt_(NSLocalizedString("Choose", "Button title"))
        panel.setAllowsMultipleSelection_(True)
        panel.setCanChooseDirectories_(False)
        panel.setCanChooseFiles_(True)
        if panel.runModal() != 1:           # NSModalResponseOK
            return
        paths = []
        for url in panel.URLs():
            try:
                paths.append(str(url.path()))
            except Exception:
                continue
        if paths:
            self.confirmAndSendFiles(paths)

    @objc.IBAction
    def showSmileys_(self, sender):
        """Hand the picker to the conversation, which owns it.

        The panel outlives a click -- it is transient, but it is also one
        popover reused rather than a new one each time -- so it belongs
        to the viewer, which lasts as long as the conversation, and not
        to a button.
        """
        delegate = self.delegate
        handler = getattr(delegate, 'showSmileyPicker', None) if delegate else None
        if handler is None:
            return
        try:
            handler(sender)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the smiley picker: %s' % e)

    # -- recording ---------------------------------------------------------

    @objc.IBAction
    def recordAudio_(self, sender):
        """Start a voice note, or stop one already running.

        Click to start and click again to stop, rather than press and
        hold: a hold that has to survive a window losing focus, a scroll
        wheel and a trackpad losing contact is a gesture that drops takes,
        and a desktop has room for a bar with a stop key in it.
        """
        if self._recorder_bar is not None:
            if self._recorder_bar.recording:
                self.audioBarStop()
            return
        if not self._canRecord():
            return
        request_microphone(self._microphoneAnswered)

    @objc.python_method
    @run_in_gui_thread
    def _microphoneAnswered(self, granted):
        """Begin the take, or say why there will not be one.

        The refusal is shown in the transcript rather than in an alert:
        the user pressed a button in the composer and the answer belongs
        where they were looking, and an alert for a permission they can
        only change in System Settings is a dialog with nothing to press.
        """
        if not granted:
            self.showSystemMessage(
                NSLocalizedString("Blink cannot use the microphone. Allow it in "
                                  "System Settings, under Privacy & Security.",
                                  "Label"),
                ISOTimestamp.now(), is_error=True)
            return
        if self._recorder_bar is not None:
            return
        other = NativeChatViewController._active_recorder
        if other is not None and other is not self:
            other.audioBarCancel()
        if AudioRecorder().start() is None:
            self.showSystemMessage(
                NSLocalizedString("Cannot start recording", "Label"),
                ISOTimestamp.now(), is_error=True)
            return
        # Whatever was playing stops: a recording made over the top of a
        # message playing out of the same speakers records the message.
        AudioPlayback().stop()
        VideoPlayback().stop()
        # Told, not just stopped: the bubble that was holding the picture
        # has to give it up and go back to its poster, and nothing else
        # here is going to ask it to.
        self._refreshAudioBubbles()
        self._showRecorderBar()
        if self._recorder_bar is None:
            # The bar could not be put up, so nothing can stop the take.
            AudioRecorder().cancel()
            return
        NativeChatViewController._active_recorder = self
        self._startRecorderTimer()

    @objc.python_method
    def _showRecorderBar(self):
        """Put the bar where the composer is and take the composer away."""
        try:
            scrollview = self.inputText.enclosingScrollView()
            row = scrollview.superview() if scrollview is not None else None
            if row is None:
                return                  # the caller cancels the take
            bar = AudioRecorderView.alloc().initWithFrame_(scrollview.frame())
            bar.delegate = self
            bar.startRecording()
            if row.isFlipped():
                bar.setAutoresizingMask_(NSViewWidthSizable | NSViewMaxYMargin)
            else:
                bar.setAutoresizingMask_(NSViewWidthSizable | NSViewMinYMargin)
            row.addSubview_(bar)
            self._recorder_bar = bar
            # The field is hidden rather than emptied: whatever was half
            # typed in it is still there when the take is sent or thrown
            # away, which is the only behaviour that does not punish
            # somebody for pressing record mid-sentence.
            scrollview.setHidden_(True)
            self._layoutComposerRow()
        except Exception as e:
            BlinkLogger().log_error('Cannot show the recording bar: %s' % e)
            AudioRecorder().cancel()

    @objc.python_method
    def _layoutRecorderBar(self):
        """Sit the bar on the composer's first line, whatever height it has."""
        bar = self._recorder_bar
        if bar is None:
            return
        try:
            scrollview = self.inputText.enclosingScrollView()
            row = scrollview.superview() if scrollview is not None else None
            if row is None:
                return
            row_frame = row.bounds()
            field = scrollview.frame()
            inset = self._composer_right_inset or 0.0
            height = min(max(field.size.height, RECORDER_BAR_HEIGHT), RECORDER_BAR_HEIGHT)
            if row.isFlipped():
                y = field.origin.y
            else:
                y = field.origin.y + field.size.height - height
            # The whole composer, both its buttons included: the bar
            # carries its own controls and a paperclip peeking out from
            # under it would be a button that does nothing. Not the whole
            # ROW -- the composer stops short of that on purpose.
            left = row_frame.origin.x + 2.0
            width = (row_frame.origin.x + row_frame.size.width - inset) - left
            wanted = NSMakeRect(left, y, max(width, 1.0), height)
            current = bar.frame()
            if (abs(current.origin.x - wanted.origin.x) > 0.5
                    or abs(current.origin.y - wanted.origin.y) > 0.5
                    or abs(current.size.width - wanted.size.width) > 0.5
                    or abs(current.size.height - wanted.size.height) > 0.5):
                bar.setFrame_(wanted)
        except Exception as e:
            BlinkLogger().log_debug('Cannot place the recording bar: %s' % e)

    @objc.python_method
    def _hideRecorderBar(self):
        """Give the composer back."""
        self._stopRecorderTimer()
        bar = self._recorder_bar
        self._recorder_bar = None
        if NativeChatViewController._active_recorder is self:
            NativeChatViewController._active_recorder = None
        if bar is not None:
            # Whatever the bar was playing goes with it. The preview's
            # key is the file itself, which the transcript's own
            # book-keeping knows nothing about, so nothing else will
            # ever stop it -- and the file is about to be deleted.
            AudioPlayback().stop_for_key(bar.preview_path)
            try:
                bar.delegate = None
                bar.removeFromSuperview()
            except Exception:
                pass
        try:
            scrollview = self.inputText.enclosingScrollView()
            if scrollview is not None:
                scrollview.setHidden_(False)
                if scrollview.window() is not None:
                    scrollview.window().makeFirstResponder_(self.inputText)
        except Exception as e:
            BlinkLogger().log_debug('Cannot restore the composer: %s' % e)
        self._layoutComposerRow()

    @objc.python_method
    def _startRecorderTimer(self):
        if self._recorder_timer is not None:
            return
        self._recorder_blink_at = time.time()
        self._recorder_blink = True
        # Built unscheduled and added in the common modes rather than
        # scheduled outright: the default mode alone stops ticking while a
        # menu is down or the divider is being dragged, and a level meter
        # that freezes mid-sentence looks like a recording that stopped.
        self._recorder_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
            RECORDER_TICK_SECONDS, self, "recorderTick:", None, True)
        NSRunLoop.currentRunLoop().addTimer_forMode_(
            self._recorder_timer, NSRunLoopCommonModes)

    @objc.python_method
    def _stopRecorderTimer(self):
        timer = self._recorder_timer
        self._recorder_timer = None
        if timer is not None:
            try:
                timer.invalidate()
            except Exception:
                pass

    def recorderTick_(self, timer):
        bar = self._recorder_bar
        if bar is None:
            # No bar means no stop key, so a take still running here can
            # never be ended by anybody.
            self._stopRecorderTimer()
            if NativeChatViewController._active_recorder is self:
                AudioRecorder().cancel()
                NativeChatViewController._active_recorder = None
            return
        recorder = AudioRecorder()
        if bar.recording:
            if not recorder.tick():
                # The cap, reached. Stopped rather than thrown away: ten
                # minutes of somebody talking is not something to delete
                # on their behalf.
                self.audioBarStop()
                return
            now = time.time()
            if now - self._recorder_blink_at >= BLINK_SECONDS:
                self._recorder_blink_at = now
                self._recorder_blink = not self._recorder_blink
            bar.tick(self._recorder_blink)
        else:
            bar.tick(True)

    # -- what the bar asks for ---------------------------------------------

    @objc.python_method
    def audioBarStop(self):
        """End the take and offer it for listening to."""
        recorder = AudioRecorder()
        peaks = recorder.peaks()
        duration = recorder.elapsed()
        path = recorder.stop()
        if path is None:
            self._hideRecorderBar()
            self.showSystemMessage(
                NSLocalizedString("The recording came out empty", "Label"),
                ISOTimestamp.now(), is_error=True)
            return
        if self._recorder_bar is not None:
            self._recorder_bar.showPreview(path, peaks, duration)

    @objc.python_method
    def audioBarCancel(self):
        """Throw away a take that is still being made."""
        AudioRecorder().cancel()
        self._hideRecorderBar()

    @objc.python_method
    def audioBarDiscard(self):
        """Throw away a take that has been listened to."""
        bar = self._recorder_bar
        path = bar.preview_path if bar is not None else None
        AudioPlayback().stop_for_key(path)
        AudioRecorder().discard(path)
        self._hideRecorderBar()

    @objc.python_method
    def audioBarToggle(self):
        """Play or pause the preview."""
        bar = self._recorder_bar
        if bar is None or not bar.preview_path:
            return
        AudioPlayback().toggle(bar.preview_path, bar.preview_path)
        bar.setNeedsDisplay_(True)

    @objc.python_method
    def audioBarSeek(self, fraction):
        bar = self._recorder_bar
        if bar is None or not bar.preview_path:
            return
        # Loaded first: the player refuses to seek in a clip it is not
        # holding, and dragging the strip before ever pressing play is
        # the ordinary way to find the bit you want to check.
        playback = AudioPlayback()
        if not playback.is_current(bar.preview_path) \
                and not playback.load(bar.preview_path, bar.preview_path):
            return
        playback.seek(fraction, bar.preview_path, bar.preview_duration)

    @objc.python_method
    def audioBarSend(self):
        """Send the take, and let the recorder go.

        The peaks measured off the microphone travel with it: the server
        relays a fixed field set for a transfer and drops everything else,
        so the waveform goes as its own message exactly as mobile sends
        it -- which is also how this client receives one.
        """
        bar = self._recorder_bar
        if bar is None or not bar.preview_path:
            return
        path = bar.preview_path
        peaks = bar.preview_peaks
        duration = bar.preview_duration
        AudioPlayback().stop_for_key(path)
        self._hideRecorderBar()

        delegate = self.delegate
        sender = getattr(delegate, 'sendVoiceRecording', None) if delegate else None
        if sender is None:
            BlinkLogger().log_error('This conversation cannot send a recording')
            AudioRecorder().discard(path)
            return
        source = None
        try:
            source = sender(path, duration, peaks)
        except Exception as e:
            BlinkLogger().log_error('Cannot send the recording: %s' % e)
            # The throw can have come from either half: the transfer may
            # already be filed and uploading, or nothing may have
            # happened at all. Ask which, rather than assuming -- the
            # take is deleted below, and the answer is what decides
            # whether that deletes an upload along with it.
            source = getattr(delegate, 'last_transfer_source', None)
        # The transfer cache normally takes its own copy as the message
        # is filed, and the take in the temporary folder has then done
        # its job -- left there it would outlive the conversation. When
        # the copy could not be made the cache reads the original
        # instead, and deleting it here would delete the upload.
        if source != path:
            AudioRecorder().discard(path)

    @objc.python_method
    def close(self):
        self.rendered_messages = []
        self.pending_messages = {}
        self.stopTransferProgressTimer()
        self.stopAudioTimer()
        # typingTimer / scrollingTimer live on the base class and target
        # self as well; they must die before the release at the end of
        # this method, or CFRunLoop drops the last reference.
        self.invalidateTimers()
        # A take in progress dies with the conversation it was being made
        # in. Cancelled rather than sent: nobody pressed send, and a
        # window closing is not an instruction to publish what was said
        # into it.
        if self._recorder_bar is not None:
            if NativeChatViewController._active_recorder is self:
                AudioRecorder().cancel()
            self._hideRecorderBar()
        self._stopRecorderTimer()
        # Only if it was OURS: closing this conversation must not silence a
        # recording playing in another one.
        self._stopOwnPlayback()
        NSNotificationCenter.defaultCenter().removeObserver_(self)
        if self.messageListView is not None:
            self.messageListView.clearMessages()
        self.view.removeFromSuperview()
        if self.inputText:
            self.inputText.setOwner(None)
            self.inputText.removeFromSuperview()
        if self.outputView is not None:
            self.outputView.removeFromSuperview()
        self.release()

    # -- renderer start ----------------------------------------------------

    @objc.python_method
    def startRendering(self):
        """Nothing to load -- the bubbles are views, not a document.

        The delegate still expects the chatViewDidLoad_ callback that used to
        come from the WebView finishing its load -- that is what starts
        history replay -- so fire it on the next runloop turn to keep the
        same asynchronous shape.
        """
        self.finishedLoading = True
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.0, self, "notifyDidLoad:", None, False)

    def notifyDidLoad_(self, timer):
        if hasattr(self.delegate, "chatViewDidLoad_"):
            self.delegate.chatViewDidLoad_(self)

    # -- helpers -----------------------------------------------------------

    @objc.python_method
    def _format_timestamp(self, timestamp):
        if timestamp is None:
            timestamp = ISOTimestamp.now()
        if not isinstance(timestamp, datetime.datetime):
            return str(timestamp)
        if timestamp.date() != datetime.date.today():
            return time.strftime("%F %H:%M", time.localtime(calendar.timegm(timestamp.utctimetuple())))
        return time.strftime("%H:%M", time.localtime(calendar.timegm(timestamp.utctimetuple())))

    @objc.python_method
    def _sender_label(self, sender, recipient, is_private, direction):
        if is_private and recipient:
            if direction == 'outgoing':
                return NSLocalizedString("Private message to %s", "Label") % recipient
            return NSLocalizedString("Private message from %s", "Label") % sender
        if sender is not None:
            return sender
        account = self.account
        if account is None:
            return ''
        if hasattr(self.delegate, "sessionController"):
            try:
                nickname = self.delegate.sessionController.nickname
            except Exception:
                nickname = None
            return nickname or account.display_name or account.id
        return account.display_name or account.id

    @objc.python_method
    def _avatar_name(self, sender):
        """Name the initials fallback is derived from.

        Deliberately not the sender *label*: that can read "Private message
        from bob@example.com", which would render as "PM".
        """
        if sender:
            return sender
        account = self.account
        if account is None:
            return ''
        return account.display_name or account.id

    @objc.python_method
    def _log_avatar(self, name, icon_path):
        """Log which avatar a contact resolved to, once per contact."""
        logged = self.__dict__.setdefault('_logged_avatars', set())
        key = (name or '', icon_path or '')
        if key in logged:
            return
        logged.add(key)
        from Avatars import avatar_initials
        from MessageBubbleView import _image
        who = name or 'me'
        if icon_path and _image(icon_path) is not None:
            BlinkLogger().log_info('Avatar for %s: %s' % (who, icon_path))
        else:
            BlinkLogger().log_info('Avatar for %s: no image%s, drawing initials "%s"'
                                   % (who, (' at %s' % icon_path) if icon_path else '',
                                      avatar_initials(name)))

    @objc.python_method
    def _isConferenceTranscript(self):
        """Whether this transcript is a conference room's (MSRP to a focus, or its chat over the video room)."""
        session = getattr(self.delegate, 'sessionController', None)
        if session is None:
            return False
        try:
            return bool(session.remote_focus or session.is_conference or getattr(self.delegate, 'videoroom_chat', None) is not None)
        except Exception:
            return False

    @objc.python_method
    def _senderIdentity(self, direction, sender, recipient, is_private, icon_path):
        """Resolve display name, avatar name and icon ONCE per conversation side.

        A 1:1 conversation has exactly two speakers, and the per-message
        values are not stable: history replay derives the sender from
        cpim_from, so the same person arrives as a display name on one row
        and a bare URI on the next, and iconPathForURI hands back the generic
        placeholder for some rows and a real photo for others. Resolving once
        per direction and reusing it keeps the name and the avatar identical
        for every message from that side, which is also what makes turn-based
        grouping stable.
        """
        if is_private:
            # a private message names its own counterparty; never cache it
            return self._mangled_identity(
                (self._sender_label(sender, recipient, is_private, direction),
                 self._avatar_name(sender), icon_path), direction)

        if self._isConferenceTranscript():
            # A conference: every message is labelled with its own author (display name or address), never
            # with the room, and the avatar is that person's initials -- the room's picture belongs to none
            # of them. Mine are labelled with my display name or address, not a nickname.
            if direction == 'outgoing':
                account = self.account
                label = sender or (account.display_name or str(account.id) if account is not None else '')
                icon = icon_path
            else:
                label = sender or ''
                icon = None
            return self._mangled_identity((label, label, icon), direction)

        # The cache holds the REAL identity. Mangling is applied on the way
        # out, so that turning the setting on or off can re-apply it to
        # bubbles that are already on screen without having to work out
        # what their real sender was.
        cache = self.__dict__.setdefault('_sender_identities', {})
        entry = cache.get(direction)
        if entry is None:
            entry = (self._sender_label(sender, recipient, is_private, direction),
                     self._avatar_name(sender), icon_path)
            cache[direction] = entry
            self._log_avatar(entry[1], entry[2])
        return self._mangled_identity(entry, direction)

    @objc.python_method
    def refreshSenderIdentities(self):
        """Re-apply the mangling to bubbles already drawn.

        Called when the setting is toggled. The real identity is still in
        the cache, so every bubble can be re-labelled where it stands --
        re-rendering the whole transcript would lose the scroll position,
        which is the one thing a screenshot cannot afford to lose.
        """
        from ContactMangler import mangling_enabled
        view = self.messageListView
        if view is None:
            return
        cache = self.__dict__.get('_sender_identities', {})
        enabled = mangling_enabled()
        for bubble in view.subviews():
            direction = getattr(bubble, 'direction', None)
            entry = cache.get(direction)
            if entry is None:
                continue
            label, avatar_name, _icon = self._mangled_identity(entry, direction)
            try:
                bubble.sender_label = label
                bubble.avatar_name = avatar_name
                if enabled and getattr(bubble, 'icon_path', None):
                    # A photograph outlives the toggle otherwise. Coming
                    # back is left to the next render: nobody photographs
                    # the application with the setting off.
                    bubble.icon_path = None
                bubble.setNeedsDisplay_(True)
            except Exception as e:
                BlinkLogger().log_error('Cannot relabel a message bubble: %s' % e)

    @objc.python_method
    def _mangled_identity(self, entry, direction):
        """The identity a bubble is DRAWN with, while mangling is on.

        Applied here rather than inside _sender_label, because that one is
        also what the log line and the turn-grouping key are built from.
        Outgoing is me -- my own account, which is on the picture too --
        and incoming is the other party, keyed by the address the
        conversation is filed under so the bubble, the header and the
        contact row all name the same invented person.
        """
        from ContactMangler import (mangling_enabled, mangled_text,
                                    mangled_name, mangled_account_label)
        if not mangling_enabled():
            return entry
        label, avatar_name, icon_path = entry
        if direction == 'outgoing':
            return (mangled_account_label(label),
                    mangled_account_label(avatar_name), icon_path)
        uri = None
        for attr in ('remote_uri',):
            value = getattr(self.delegate, attr, None)
            if value:
                uri = str(value)
                break
        # The label can be a sentence ("Private message from ..."), the
        # avatar name never is.
        return (mangled_text(label, uri=uri, name=avatar_name),
                mangled_name(avatar_name, uri=uri), icon_path)

    @objc.python_method
    def _newBubble(self):
        from Foundation import NSMakeRect
        bubble = MessageBubbleView.alloc().initWithFrame_(NSMakeRect(0, 0, 100, 20))
        bubble.renderer = self
        return bubble

    @objc.python_method
    def hasRenderedMessage(self, msgid):
        """Whether a message with this id is already in the transcript.

        Asked by the history replay before it draws a stored row. The
        view's own index is the authority rather than rendered_messages:
        the index is what append/prepend/insert all write to and what
        deletion removes from, so it cannot disagree with what is on
        screen.
        """
        if not msgid or self.messageListView is None:
            return False
        try:
            return self.messageListView.viewForMessageId_(str(msgid)) is not None
        except Exception:
            return False

    @objc.python_method
    def _insert(self, bubble, msgid, before):
        if self.messageListView is None:
            return
        _t = load_trace_tick()
        at_bottom = self.messageListView.isScrolledToBottom()
        if before:
            self.messageListView.prependMessageView_(bubble, msgid)
        else:
            sibling = self._insertionSibling(bubble)
            if sibling is not None:
                self.messageListView.insertMessageView_beforeView_(bubble, msgid, sibling)
            else:
                self.messageListView.appendMessageView_(bubble, msgid, scroll_to_bottom=at_bottom)
        load_trace_bucket('- list append', _t)
        _t = load_trace_tick()
        self._updateDividersAround(bubble)
        load_trace_bucket('- dividers', _t)
        # A bubble is born as a message. If the transcript is currently a
        # grid, it has to be born as a tile instead -- otherwise it is
        # measured as a full-width message and then squeezed into a cell,
        # which draws its picture at message size inside a thumbnail: the
        # magnified fragment. This must happen BEFORE _attachTransfer,
        # which is what renders the picture.
        grid = self.message_filter in GRID_CATEGORIES
        if bool(getattr(bubble, 'grid_mode', False)) != grid:
            bubble.grid_mode = grid
            bubble.invalidateLayout()
        if getattr(bubble, 'highlight_text', None) != (self.search_text or None):
            bubble.highlight_text = self.search_text or None
            bubble.invalidateLayout()
        # A page fetched by scrolling back arrives into a grid that may
        # already have ticks in it. It draws its own empty checkbox from
        # grid_mode alone; all it needs is to arrive unticked.
        if getattr(bubble, 'selected', False):
            bubble.selected = False
        _t = load_trace_tick()
        self._attachTransfer(bubble)
        load_trace_bucket('- transfer', _t)
        # A link that arrived before its reply -- mobile sends it first, so
        # on a live exchange this is the usual order.
        _t = load_trace_tick()
        if hasattr(self.delegate, 'reply_target_for'):
            self._attachReply(bubble, self.delegate.reply_target_for(msgid))
        load_trace_bucket('- reply link', _t)
        self.setNeedsMediaFetch()
        _t = load_trace_tick()
        self.setNeedsHistoryChrome()
        load_trace_bucket('- chrome', _t)
        _t = load_trace_tick()
        if not self.bubbleMatchesFilter(bubble, self.message_filter):
            bubble.setHidden_(True)
        self.setNeedsFilterRebuild()
        # Always, not only in a grid: the day rules of a filtered page need
        # tidying whether or not it is laid out as tiles.
        self.setNeedsDividerSweep()
        load_trace_bucket('- filter', _t)

    @objc.python_method
    def _epoch(self, stamp):
        """Seconds since the epoch, for timestamps of mixed shapes.

        Live messages carry a tz-aware ISOTimestamp and replayed history a
        naive datetime out of SQLite. Comparing the two directly raises, and
        the naive ones are UTC -- which is what utctimetuple assumes.
        """
        if stamp is None:
            return None
        try:
            return calendar.timegm(stamp.utctimetuple())
        except Exception:
            return None

    # -- day dividers ------------------------------------------------------

    DATE_PREFIX = '__date__:'

    @objc.python_method
    def _dayKey(self, stamp):
        """The local calendar day a timestamp falls on, or None.

        Local, not UTC: a message sent at 23:30 belongs to the day the user
        remembers sending it, not the one the server stored it under.
        """
        epoch = self._epoch(stamp)
        if epoch is None:
            return None
        parts = time.localtime(epoch)
        return (parts.tm_year, parts.tm_mon, parts.tm_mday)

    @objc.python_method
    def _dayLabel(self, key):
        today = datetime.date.today()
        day = datetime.date(*key)
        delta = (today - day).days
        if delta == 0:
            return NSLocalizedString("Today", "Label")
        if delta == 1:
            return NSLocalizedString("Yesterday", "Label")
        if 0 < delta < 7:
            return day.strftime('%A')
        if day.year == today.year:
            return day.strftime('%A, %d %B')
        return day.strftime('%d %B %Y')

    MONTH_PREFIX = '__month__:'

    @objc.python_method
    def _monthKey(self, stamp):
        """The local calendar month a timestamp falls on, or None."""
        key = self._dayKey(stamp)
        return None if key is None else key[:2]

    @objc.python_method
    def _monthLabel(self, key):
        """Always with the year on it.

        A day rule can say "Tuesday" because the messages around it place
        it, but a grid is a wall of pictures with no other dates in it, and
        "August" over one of several walls is a question rather than an
        answer -- the page reaches back through years, and this year's
        August looks exactly like the last one.
        """
        return datetime.date(key[0], key[1], 1).strftime('%B %Y')

    @objc.python_method
    def _isDivider(self, view):
        return getattr(view, 'kind', None) == MessageBubbleView.KIND_DATE

    @objc.python_method
    def _isMonthDivider(self, view):
        return bool(getattr(view, 'is_month', False))

    @objc.python_method
    @run_in_gui_thread
    def setNeedsDividerSweep(self):
        """Coalesce the rules pass: which rules belong depends on the page.

        A page inserts fifty bubbles one at a time and every rule between
        them is a function of all fifty -- which month each tile falls in,
        and whether a day still has anything under it once the filter has
        hidden what does not match.

        On the GUI thread for the same reason as setNeedsFilterRebuild: a
        timer armed off it never fires and wedges the flag.
        """
        if self._month_dividers_pending:
            return
        self._month_dividers_pending = True
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.25, self, "dividerSweepTimer:", None, False)

    def dividerSweepTimer_(self, timer):
        self._month_dividers_pending = False
        # One layout for the two passes: the month rules move views about
        # and the visibility pass then decides what is left standing over
        # nothing, and laying out between them draws a page that is right
        # in neither.
        self._rebuildMonthDividers()
        self._refreshDividerVisibility()
        if self.messageListView is not None:
            self.messageListView.layoutMessages()

    @objc.python_method
    def _refreshDividerVisibility(self):
        """Hide a rule that no longer heads anything.

        A day rule is placed when its first message is inserted, and the
        filter hides messages one at a time afterwards -- so a filter that
        keeps one message out of a page of fifty left ten date pills
        standing over nothing. The Links filter shows it worst, because it
        narrows a page of text down to the few that carry a link.

        Walked backwards, which is the only direction that answers the
        question in one pass: a rule heads whatever follows it, so by the
        time it is reached the answer -- did anything visible come after --
        is already known.
        """
        if self.messageListView is None:
            return
        try:
            changed = False
            follows = False
            for view in reversed(list(self.messageListView.subviews())):
                if self._isDivider(view):
                    hidden = not follows
                    if bool(view.isHidden()) != hidden:
                        view.setHidden_(hidden)
                        changed = True
                    # Whatever came after this rule belongs to it, not to
                    # the rule above.
                    follows = False
                elif not view.isHidden():
                    follows = True
            if changed:
                BlinkLogger().log_debug('Date rules tidied for the %s filter'
                                        % (self.message_filter or 'all'))
        except Exception as e:
            BlinkLogger().log_error('Cannot tidy the date rules: %s' % e)

    @objc.python_method
    def _rebuildMonthDividers(self):
        """A month rule above the first tile of each month.

        A grid has no day rules -- a day of photographs is a handful of
        tiles and a rule between every one of them is more rule than
        picture -- but a page of fifty images can reach back a year, and a
        wall with no dates in it says nothing about when any of it
        happened. So the grid is broken by month instead: each month is its
        own wall under its own heading.

        Rebuilt in one pass rather than maintained per insert like the day
        rules: the whole point is that the page is now short (fifty tiles),
        and a pass over fifty views is cheaper than the bookkeeping that
        keeps a day rule correct as messages arrive out of order.
        """
        if self.messageListView is None:
            return
        try:
            for view in list(self.messageListView.subviews()):
                if self._isMonthDivider(view):
                    self.messageListView.removeMessageView_(view)

            if self.message_filter not in GRID_CATEGORIES:
                return

            previous = None
            for view in list(self.messageListView.subviews()):
                if self._isDivider(view) or view.isHidden():
                    continue
                key = self._monthKey(getattr(view, 'message_timestamp', None))
                if key is None or key == previous:
                    continue
                previous = key
                divider = self._newBubble()
                divider.configure(msgid='%s%d-%02d' % ((self.MONTH_PREFIX,) + key),
                                  kind=MessageBubbleView.KIND_DATE,
                                  content=self._monthLabel(key),
                                  message_timestamp=None,
                                  expand_smileys=False)
                divider.is_month = True
                self.messageListView.insertMessageView_beforeView_(
                    divider, divider.msgid, view)
        except Exception as e:
            BlinkLogger().log_error('Cannot place the month rules: %s' % e)

    @objc.python_method
    def _indexOfView(self, views, view):
        """Where `view` sits in the list, or None.

        list(views).index(view) reads the same, and costs a PyObjC proxy for
        every subview in the transcript on every call -- three calls per
        inserted message, so replaying a page bridged tens of thousands of
        objects for three integers. NSArray finds it by pointer without
        crossing the bridge at all.
        """
        index = views.indexOfObjectIdenticalTo_(view)
        return None if index == NSNotFound else index

    @objc.python_method
    def _neighbourMessage(self, index, step):
        """The nearest real message from index, walking by step, or None."""
        views = self.messageListView.subviews()
        count = views.count()
        index += step
        while 0 <= index < count:
            view = views.objectAtIndex_(index)
            if not self._isDivider(view):
                return view
            index += step
        return None

    @objc.python_method
    def _makeDivider(self, key):
        divider = self._newBubble()
        divider.configure(msgid='%s%d-%02d-%02d' % ((self.DATE_PREFIX,) + key),
                          kind=MessageBubbleView.KIND_DATE,
                          content=self._dayLabel(key),
                          message_timestamp=None,
                          expand_smileys=False)
        return divider

    @objc.python_method
    def _ensureDividerAbove(self, view, key):
        """Put a divider for `key` directly above `view`, and only one.

        A divider's id is its day, and the list indexes views by id -- so a
        second divider for the same day does not replace the first, it
        hides it from every later lookup while leaving it on screen. That
        is how two "Today" rules ended up in one transcript. An existing
        divider for this day is therefore MOVED rather than duplicated.
        """
        views = self.messageListView.subviews()
        index = self._indexOfView(views, view)
        if index is None:
            return
        if index > 0 and self._isDivider(views.objectAtIndex_(index - 1)):
            return

        msgid = '%s%d-%02d-%02d' % ((self.DATE_PREFIX,) + key)
        existing = self.messageListView.viewForMessageId_(msgid)
        if existing is not None:
            # Somewhere else in the transcript, and no longer where it
            # belongs: take it out before putting one back.
            self.messageListView.removeMessageView_(existing)

        divider = self._makeDivider(key)
        self.messageListView.insertMessageView_beforeView_(divider, divider.msgid, view)

    @objc.python_method
    def _removeDividerAbove(self, view):
        views = self.messageListView.subviews()
        index = self._indexOfView(views, view)
        if index is None:
            return
        if index > 0:
            above = views.objectAtIndex_(index - 1)
            if self._isDivider(above):
                # By view, not by id: two dividers can share a day, and
                # removing by id would take whichever one the index holds.
                self.messageListView.removeMessageView_(above)

    @objc.python_method
    def _updateDividersAround(self, bubble):
        """Keep exactly one divider above the first message of each day.

        Done locally around the message just inserted rather than by walking
        the transcript: history replay inserts thousands of messages one at
        a time, and a full pass per insert is quadratic.
        """
        if self.messageListView is None or self._isDivider(bubble):
            return
        if self.message_filter in GRID_CATEGORIES:
            # A grid is dated by month, not by day: see _rebuildMonthDividers.
            return
        key = self._dayKey(getattr(bubble, 'message_timestamp', None))
        if key is None:
            return
        try:
            views = self.messageListView.subviews()
            index = self._indexOfView(views, bubble)
            if index is None:
                return
            previous = self._neighbourMessage(index, -1)
            following = self._neighbourMessage(index, +1)

            if previous is None or self._dayKey(previous.message_timestamp) != key:
                self._ensureDividerAbove(bubble, key)

            if following is not None:
                next_key = self._dayKey(following.message_timestamp)
                if next_key == key:
                    # this message now opens the day, so the divider that
                    # used to sit above the next one is redundant
                    self._removeDividerAbove(following)
                elif next_key is not None:
                    self._ensureDividerAbove(following, next_key)
        except Exception as e:
            BlinkLogger().log_error('Cannot place a day divider: %s' % e)

    @objc.python_method
    def _pruneOrphanDividers(self):
        """Drop dividers that no longer head a day.

        Deleting the last message of a day would otherwise leave its date
        stranded, and deleting the first would leave two dividers stacked.
        Cheap to check because a divider is only ever orphaned next to the
        message that was just removed.
        """
        if self.messageListView is None:
            return
        try:
            views = list(self.messageListView.subviews())
            for index, view in enumerate(views):
                if not self._isDivider(view):
                    continue
                below = views[index + 1] if index + 1 < len(views) else None
                if below is None or self._isDivider(below):
                    self.messageListView.removeMessageId_(view.msgid)
        except Exception as e:
            BlinkLogger().log_error('Cannot prune day dividers: %s' % e)

    @objc.python_method
    def _insertionSibling(self, bubble):
        """The first message that belongs after this one, or None to append.

        Ordinary traffic arrives in order and appends, which is the fast path
        checked first. An edited message is resent under its ORIGINAL
        timestamp, though, so it has to slot back into the middle where the
        user last saw it.
        """
        stamp = self._epoch(getattr(bubble, 'message_timestamp', None))
        if stamp is None or self.messageListView is None:
            return None
        try:
            views = self.messageListView.subviews()
            count = views.count()
            if not count:
                return None
            last = self._epoch(getattr(views.objectAtIndex_(count - 1),
                                       'message_timestamp', None))
            if last is None or stamp >= last:
                return None
            for index in range(count):
                view = views.objectAtIndex_(index)
                other = self._epoch(getattr(view, 'message_timestamp', None))
                if other is not None and other > stamp:
                    return view
        except Exception as e:
            BlinkLogger().log_error('Cannot place a message by timestamp: %s' % e)
        return None

    @objc.python_method
    def updateHistoryChrome(self):
        """Say what is loaded, and give the strip only the rows it needs.

        The range label describes the page on screen, so it goes with the
        page: over an empty transcript it has nothing to describe. The
        search field answers a different question -- whether there is
        anything to search -- and keeps its row while the conversation has
        stored history, because the transcript a search empties is exactly
        when the field is needed most.

        A row that hides collapses rather than leaving its space behind it;
        an empty band over the filter chips is how a conversation with
        nothing yet to say about its history used to look.
        """
        try:
            has_messages = bool(self.rendered_messages)
        except Exception:
            has_messages = False
        # The search field outlives the messages on screen. A query that
        # matched nothing empties the transcript, and a field that hides
        # itself then takes away the only way to clear the query -- the
        # conversation is stuck showing nothing with no control to say so.
        # So it stays for as long as there is anything to search: a page on
        # screen, a query in the box, or a conversation with stored history.
        try:
            stored = int(getattr(self.delegate, 'total_history_messages', 0) or 0)
        except (TypeError, ValueError):
            stored = 0
        searchable = has_messages or bool(self.search_text) or stored > 0
        if self.lastMessagesLabel is not None:
            self.lastMessagesLabel.setHidden_(not has_messages and not (self.search_text and self.search_summary))
        if self.searchMessagesBox is not None:
            self.searchMessagesBox.setHidden_(not searchable)
        # Whatever just hid or came back, the strip has to be re-stacked:
        # a hidden row that keeps its space is a band of empty linen over
        # the filter chips.
        self._layoutHistoryChrome()
        self._logHistoryChromeIfChanged(has_messages, stored, searchable)
        control = self.messageFilterControl
        if control is not None and not control.isHidden():
            # The width picker and the fetch-everything button are placed
            # against the chips' own frame, which the re-stack just moved.
            self._layoutFilterRow(self.message_filter in GRID_CATEGORIES)

        if self.lastMessagesLabel is None:
            return
        # Set here as well as in the nib: this label sits over the linen, and
        # a fixed grey that reads on one appearance disappears on the other.
        # labelColor, not secondaryLabelColor: the latter is a half-alpha
        # grey that, at the small size this is drawn at, all but vanishes
        # over the grey window background. Both resolve at draw time, so a
        # theme switch is still followed with the transcript open.
        try:
            self.lastMessagesLabel.setTextColor_(NSColor.labelColor())
        except Exception as e:
            BlinkLogger().log_debug('Cannot set the history label colour: %s' % e)
        if self.search_text and self.search_summary:
            # what was found stands in for the loaded range (and is logged as it)
            range_text = self.search_summary
            parts = [range_text]
        else:
            range_text = self.loadedRangeLabel()
            parts = [text for text in (range_text, self.history_note,
                                       self.scrollBackHint()) if text]
        text = u' \u2014 '.join(parts)
        try:
            self.lastMessagesLabel.setStringValue_(text)
        except Exception:
            pass

        # The same sentence the user is reading above the transcript. Logged
        # on change rather than on every refresh: this runs again whenever the
        # stored total lands, a filter narrows the view or the window is
        # resized, and none of those are news unless the range itself moved.
        # Only once there is a range to report: the note is set before the
        # first bubble is inserted, and "Showing Hold up-scrolling..." says
        # nothing.
        if range_text and text != self._history_chrome_text:
            self._history_chrome_text = text
            try:
                self.delegate.log_info('Showing %s' % text)
            except AttributeError:
                BlinkLogger().log_info('Showing %s' % text)

    @objc.python_method
    def historyChromeSummary(self):
        """One line describing the strip above the transcript as it is now.

        For each widget: hidden or shown, its vertical extent, and whether
        the transcript's frame overlaps it -- a shown widget under the
        scroll view is exactly as invisible as a hidden one, and the two
        need different fixes. Then the geometry the collapse works from.
        """
        output = self.outputView
        container = output.superview() if output is not None else None
        if container is None:
            return 'no container'
        out = output.frame()
        parts = ['container h=%.0f' % container.bounds().size.height,
                 'transcript y=%.0f..%.0f' % (out.origin.y, out.origin.y + out.size.height)]
        for name in ('lastMessagesLabel', 'searchMessagesBox', 'messageFilterControl'):
            widget = getattr(self, name, None)
            if widget is None:
                parts.append('%s=none' % name)
                continue
            frame = widget.frame()
            state = 'hidden' if widget.isHidden() else 'shown'
            if widget.superview() != container:
                state += ',elsewhere'
            elif not widget.isHidden() and NSIntersectsRect(frame, out):
                state += ',UNDER-TRANSCRIPT'
            elif frame.origin.y + frame.size.height > container.bounds().size.height + 0.5 \
                    or frame.origin.y < -0.5:
                state += ',OUTSIDE'
            parts.append('%s=%s y=%.0f..%.0f' % (name, state, frame.origin.y,
                                                  frame.origin.y + frame.size.height))
        if self._chrome_rows is None:
            parts.append('rows=not captured')
        else:
            parts.append('rows=%d ref_h=%.0f inset=%.0f applied=%s'
                         % (len(self._chrome_rows), self._chrome_ref_height or 0.0,
                            self._chrome_output_inset or 0.0, self._chrome_applied))
        return '; '.join(parts)

    @objc.python_method
    def _logHistoryChromeIfChanged(self, has_messages, stored, searchable):
        """Say why the range label and the search field are or are not shown."""
        try:
            label = self.lastMessagesLabel
            search = self.searchMessagesBox
            state = (bool(label is not None and not label.isHidden()),
                     bool(search is not None and not search.isHidden()),
                     bool(has_messages), stored, bool(self.search_text),
                     self.historyChromeSummary())
        except Exception as e:
            BlinkLogger().log_error('Cannot describe the transcript chrome: %s' % e)
            return
        if state == self._history_chrome_state:
            return
        self._history_chrome_state = state
        text = ('History chrome: range label %s, search %s (rendered=%d, stored=%s, query=%s) -- %s'
                % ('shown' if state[0] else 'hidden',
                   'shown' if state[1] else 'hidden',
                   len(self.rendered_messages or []), stored,
                   'yes' if state[4] else 'no', state[5]))
        try:
            self.delegate.log_info(text)
        except AttributeError:
            BlinkLogger().log_info(text)

    @objc.python_method
    def setHistoryNote(self, text):
        """A word about the history itself, kept beside the loaded range.

        The conversation used to write straight into the label to say it
        had reached the beginning of history, which meant whichever of the
        two facts was written last was the only one shown.
        """
        self.history_note = text or ''
        self.updateHistoryChrome()

    @objc.python_method
    def loadedMessageRange(self):
        """(oldest, newest, count) of the messages currently on screen.

        Read off the bubbles rather than out of rendered_messages so that a
        filter narrows it too: the label describes what the user is looking
        at, not what happens to still be in memory behind it. Dividers and
        system notes are not messages and carry no timestamp of their own.
        """
        oldest = newest = None
        count = 0
        if self.messageListView is None:
            return None, None, 0
        try:
            views = list(self.messageListView.subviews())
        except Exception:
            return None, None, 0

        for view in views:
            if getattr(view, 'kind', None) in (MessageBubbleView.KIND_DATE,
                                               MessageBubbleView.KIND_SYSTEM):
                continue
            try:
                if view.isHidden():
                    continue
            except Exception:
                pass
            when = getattr(view, 'message_timestamp', None)
            if not isinstance(when, datetime.datetime):
                continue
            count += 1
            if oldest is None or when < oldest:
                oldest = when
            if newest is None or when > newest:
                newest = when
        return oldest, newest, count

    @objc.python_method
    def _rangeStamp(self, when, with_date=True):
        try:
            local = time.localtime(calendar.timegm(when.utctimetuple()))
        except Exception:
            return str(when)
        return time.strftime('%d %b %H:%M' if with_date else '%H:%M', local)

    @objc.python_method
    def scrollBackHint(self):
        """The offer to fetch older messages, when there are any to fetch.

        Composed here rather than asserted by the conversation, because
        this is the only place that knows both numbers: what is on screen,
        and what the conversation holds. Set from the replay it was
        unconditional -- every page that came back with rows offered more,
        including the page that had just shown the user everything there
        was, which is an offer that does nothing and reads as a promise the
        transcript is hiding something.

        The conversation probes for it after each page and says so through
        setMoreHistoryAvailable. It is NOT derived from the stored-message
        total: that counts every row, including the reply links, waveforms
        and read receipts that never become bubbles, so a conversation
        showing all of itself still compared as though it were hiding
        something.

        Unknown counts as available: the capability is real, and refusing
        to mention it because a probe did not come back hides something
        that does work.
        """
        if not self._more_history or not self._user_scrolled_up:
            return ''
        _oldest, _newest, count = self.loadedMessageRange()
        if not count:
            return ''
        return NSLocalizedString("Hold up-scrolling to load more messages...", "Label")

    @objc.python_method
    @run_in_gui_thread
    def setMoreHistoryAvailable(self, available):
        """Note whether scrolling back would find anything, and redraw."""
        available = bool(available)
        if available == self._more_history:
            return
        self._more_history = available
        self.updateHistoryChrome()

    @objc.python_method
    def loadedRangeLabel(self):
        """"120 messages, 12 Jul 08:00 - 26 Aug 17:40", or '' for none."""
        oldest, newest, count = self.loadedMessageRange()
        if not count or oldest is None or newest is None:
            return ''

        if count == 1:
            counted = NSLocalizedString("1 message", "Label")
        else:
            counted = NSLocalizedString("%d messages", "Label") % count

        if oldest == newest:
            return '%s, %s' % (counted, self._rangeStamp(newest))
        # Within one day the date is said once; across days both ends carry
        # their own, since "08:00 - 17:40" over three weeks says nothing.
        same_day = oldest.date() == newest.date()
        return '%s, %s \u2013 %s' % (counted,
                                     self._rangeStamp(oldest),
                                     self._rangeStamp(newest, not same_day))

    @objc.python_method
    def bubbleDidRequestDelete(self, msgid):
        """Delete a message, once the user has said so out loud.

        Asked rather than done: this is reached from a trash glyph a
        mis-aimed click can land on and from a menu item next to Copy, and
        the thing it destroys cannot be fetched back -- the row goes, and
        with it the only record this device has of the message.

        Whether the OTHER side loses it too is a second question, and
        deliberately not the default. Deleting your own copy is tidying;
        reaching into someone else's transcript is not, and it is offered
        only for a message this account sent, because that is the only one
        the other end will accept a removal for.
        """
        remote = self._confirmDelete(msgid)
        if remote is None:
            return                      # cancelled
        # A recording cannot go on playing out of a message that is being
        # removed -- the file underneath it is about to be gone.
        AudioPlayback().stop_for_key(str(msgid))
        VideoPlayback().stop_for_key(str(msgid))
        delete = getattr(self.delegate, 'delete_message', None)
        if delete is None:
            return
        BlinkLogger().log_info('Deleting message %s%s'
                               % (msgid, ' here and on the other side' if remote
                                  else ' on this computer'))
        try:
            delete(msgid, local=not remote)
        except TypeError:
            # A delegate from before the local/remote split. Its delete
            # sends the removal on, so it is only safe for the answer the
            # user actually gave.
            if remote:
                delete(msgid)
            else:
                BlinkLogger().log_error('This conversation cannot delete a message '
                                        'without telling the other side; nothing was deleted')

    @objc.python_method
    def _peerIdentity(self):
        """(name, avatar path) for the other side of this conversation.

        Read from the identity the transcript already resolved for incoming
        messages, which is the one on every bubble from them -- so a panel
        that speaks about someone shows the same face and the same name the
        conversation does. Falls back to the delegate for a conversation
        that has nothing incoming in it yet: a thread where only we have
        spoken still has a recipient.
        """
        name = icon = None
        entry = self.__dict__.get('_sender_identities', {}).get('incoming')
        if entry:
            name, icon = entry[1], entry[2]
        delegate = self.delegate
        name = name or getattr(delegate, 'display_name', None) \
            or getattr(delegate, 'remote_uri', None)
        if not icon:
            uri = getattr(delegate, 'remote_uri', None)
            try:
                from AppKit import NSApp
                if uri:
                    icon = NSApp.delegate().contactsWindowController.iconPathForURI(str(uri))
            except Exception as e:
                BlinkLogger().log_debug('No avatar for %s: %s' % (uri, e))
        return str(name or ''), icon

    @objc.python_method
    def _isConversationWithSelf(self):
        """Whether the other side of this conversation is our own account.

        There is no remote party to delete anything for: a message to
        ourselves already goes to every device of the account, and the
        "for the other side too" tick would name ourselves.
        """
        delegate = self.delegate

        def bare(uri):
            text = str(uri or '').strip().lower()
            if text.startswith('sip:') or text.startswith('sips:'):
                text = text.split(':', 1)[1]
            return text.split(';', 1)[0]

        remote = bare(getattr(delegate, 'remote_uri', None))
        if not remote:
            return False
        local = bare(getattr(delegate, 'local_uri', None))
        if not local:
            account = getattr(delegate, 'account', None)
            local = bare(getattr(account, 'id', None))
        return bool(local) and remote == local

    @objc.python_method
    def _confirmDelete(self, msgid):
        """Ask before deleting. None to cancel, or whether to delete remotely.

        The tick is only put on the panel for an outgoing message, so the
        answer for an incoming one is always "just here" without the user
        having to be told why the choice is missing.
        """
        bubble = None
        if self.messageListView is not None:
            bubble = self.messageListView.viewForMessageId_(self._strip_c(msgid))
        outgoing = str(getattr(bubble, 'direction', '') or '') == 'outgoing'
        # No remote copy to delete in a conversation with ourselves.
        offer_remote = outgoing and not self._isConversationWithSelf()
        name = None
        meta = getattr(bubble, 'transfer_meta', None)
        if isinstance(meta, dict):
            # display_name, not the raw envelope: an encrypted transfer
            # travels as <name>.asc, and .asc is how it was carried rather
            # than what it is. The bubble does not show it, the Finder
            # never sees it, and a panel asking "Delete Photo.jpg.asc?"
            # is asking about a file the user has never been shown.
            name = display_name(meta) or meta.get('filename')

        peer, icon_path = self._peerIdentity()

        try:
            alert = NSAlert.alloc().init()
            # The other side's face, not the application's. A panel that is
            # about to take something out of a conversation should say which
            # conversation, and the avatar says it before the sentence does.
            try:
                from Avatars import avatar_image
                avatar = avatar_image(icon_path, peer, 64.0)
                if avatar is not None:
                    alert.setIcon_(avatar)
            except Exception as e:
                BlinkLogger().log_debug('No avatar on the delete panel: %s' % e)

            alert.setMessageText_(
                NSLocalizedString("Delete \u201c%s\u201d?", "Window title") % name
                if name else NSLocalizedString("Delete this message?", "Window title"))
            alert.setInformativeText_(
                NSLocalizedString("It will be removed from your conversation with %s on "
                                  "this computer. This cannot be undone.", "Label") % peer
                if peer else
                NSLocalizedString("It will be removed from this conversation on this "
                                  "computer. This cannot be undone.", "Label"))
            alert.addButtonWithTitle_(NSLocalizedString("Delete", "Button"))
            alert.addButtonWithTitle_(NSLocalizedString("Cancel", "Button"))

            checkbox = None
            if offer_remote:
                try:
                    from AppKit import NSSwitchButton
                except ImportError:
                    NSSwitchButton = 3
                checkbox = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 320, 18))
                checkbox.setButtonType_(NSSwitchButton)
                checkbox.setTitle_(
                    NSLocalizedString("Delete it for %s too", "Label") % peer if peer
                    else NSLocalizedString("Delete from the other side too", "Label"))
                checkbox.setState_(0)
                alert.setAccessoryView_(checkbox)

            if alert.runModal() != 1000:        # NSAlertFirstButtonReturn
                BlinkLogger().log_debug('Delete of %s cancelled' % msgid)
                return None
            return bool(checkbox.state()) if checkbox is not None else False
        except Exception as e:
            # A panel that cannot be shown is not permission to delete.
            BlinkLogger().log_error('Cannot ask about deleting %s: %s' % (msgid, e))
            return None

    @objc.python_method
    def bubbleDidRequestResend(self, msgid):
        resend = getattr(self.delegate, 'resend_message', None)
        if resend is None:
            BlinkLogger().log_info('Cannot resend %s: this view has no conversation to send it on'
                                   % msgid)
            return
        resend(msgid)

    @objc.python_method
    def bubbleDidRequestSendAgain(self, msgid, path):
        send_again = getattr(self.delegate, 'send_again', None)
        if send_again is None:
            BlinkLogger().log_info('Cannot send %s again: this view has no conversation to send it on'
                                   % msgid)
            return
        send_again(path)

    @objc.python_method
    def bubbleDidRequestEdit(self, msgid, text, timestamp=None):
        if hasattr(self.delegate, 'begin_editing_message'):
            self.delegate.begin_editing_message(msgid, text, timestamp)

    # -- audio -------------------------------------------------------------

    @objc.python_method
    def _attachAudio(self, bubble, path):
        """Turn a recording that is now on disc into a player."""
        meta = getattr(bubble, 'transfer_meta', None) or {}
        category = self.messageCategory(bubble)
        if category != 'audio' or not path:
            # Said out loud, because "the audio bubble looks the same"
            # has exactly two causes and they need telling apart: the
            # file is not on this disc yet, or the envelope classified
            # as something other than audio (a recorder that labelled a
            # voice note video/mp4 does exactly that).
            if meta:
                BlinkLogger().log_info(
                    'No player for %s: category=%s filetype=%s on-disc=%s'
                    % (meta.get('filename'), category, meta.get('filetype'),
                       bool(path)))
            return
        if getattr(bubble, 'audio_path', None) == path:
            return
        bubble.audio_path = path
        # The envelope's own duration, so the clock reads correctly before
        # the file has ever been opened by the player.
        try:
            bubble.audio_duration = float(meta.get('duration') or 0.0)
        except (TypeError, ValueError):
            bubble.audio_duration = 0.0
        # Three sources, in the order they can be trusted: the metadata
        # message the sender shipped alongside the transfer (the only place
        # a waveform can actually arrive, since the server relays a fixed
        # field set for the transfer itself), then the envelope for a
        # sender that manages to get it there, then a measurement taken
        # from the file here.
        recording = self._recordingMetadata(meta)
        bubble.audio_peaks = ((recording or {}).get('peaks')
                              or envelope_peaks(meta)
                              or derived_peaks(path))
        bubble.audio_spectrum = (recording or {}).get('spectrum') or meta.get('spectrum')
        self._logAudioEnvelope(meta)
        if not has_peaks(bubble.audio_peaks):
            self._logTransferBody(bubble, meta)
            # Ask the database whether the waveform is there and simply
            # was not applied, or was never stored at all. The two look
            # identical from the bubble and have different remedies.
            if meta.get('transfer_id') and hasattr(self.delegate, 'look_for_audio_metadata'):
                self.delegate.look_for_audio_metadata(meta['transfer_id'])
            # Only the call recorder ships peaks; a plain voice memo
            # arrives with none. The file is here and decrypted, so the
            # shape can be measured from it rather than the bubble
            # drawing a bare bar for the recordings people most want to
            # look at.
            self.measureWaveform(path)
        bubble.invalidateLayout()
        if self.messageListView is not None:
            self.messageListView.layoutMessages()

    @objc.python_method
    def _noteDecrypted(self, bubble, path):
        """Record that an armoured transfer has been opened with our key.

        Holding a local file for an encrypted transfer IS the proof: the
        cache writes one only after pgpy has handed back a plaintext, and
        it files it under the name with the .asc stripped -- so a file
        left over from a previous session says the same thing just as
        reliably as one that arrived a moment ago.

        The lock reads this. Until it is set, a bubble showing a .asc
        transfer is reporting the sender's claim about the file and
        nothing more.
        """
        meta = getattr(bubble, 'transfer_meta', None)
        if not path or not isinstance(meta, dict) or not is_encrypted(meta):
            return
        if getattr(bubble, 'transfer_decrypted', False):
            return
        bubble.transfer_decrypted = True
        bubble.invalidateLayout()

    @objc.python_method
    def _fileStamp(self, path):
        """(size, mtime) for a file, or None.

        What a refusal is remembered against. `local_file` hands out a
        path the moment there are bytes at it and a download writes
        straight to its final name, so a movie still arriving looks
        exactly like one that is all here -- and a truncated container
        yields no frame and no duration, which is exactly what a
        container we cannot play yields. Tying the verdict to the bytes
        it was reached on is what keeps a file that was merely half here
        from being written off for the rest of the session.
        """
        try:
            info = os.stat(path)
        except OSError:
            return None
        return (info.st_size, int(info.st_mtime))

    @objc.python_method
    def _attachVideo(self, bubble, path):
        """Turn a movie that is now on disc into a player with a poster."""
        meta = getattr(bubble, 'transfer_meta', None) or {}
        if self.messageCategory(bubble) != 'video' or not path:
            return
        if not is_playable(path):
            # Said out loud for the same reason the recording path says
            # it: "the video bubble looks the same" has more than one
            # cause, and a container AVFoundation will not open is a
            # different problem from a file that never arrived.
            BlinkLogger().log_info(
                'No player for %s: %s is not a container AVFoundation opens'
                % (meta.get('filename'), os.path.splitext(str(path))[1] or '(none)'))
            return
        if getattr(bubble, 'video_refused', None) == self._fileStamp(path):
            # Asked about exactly these bytes, and the answer was no. A
            # file that has since grown -- a download that was still
            # running when we looked -- has a different stamp and is
            # asked again.
            return
        if getattr(bubble, 'video_path', None) == path:
            return
        bubble.video_path = path
        # The envelope's own duration, so the bar has a scale before the
        # file has ever been opened -- a seek is a fraction OF the length,
        # and without one a drag can only ever land on the beginning.
        try:
            bubble.video_duration = float(meta.get('duration') or 0.0)
        except (TypeError, ValueError):
            bubble.video_duration = 0.0
        # The transport reads the recording's field, because it IS the
        # recording's transport: one row, two kinds of clip.
        bubble.audio_duration = bubble.video_duration
        bubble.invalidateLayout()
        if self.messageListView is not None:
            self.messageListView.layoutMessages()
        # The poster is a decode. It happens off the GUI thread and lands
        # when it lands, exactly as a measured waveform does.
        self.preparePoster(path)

    @objc.python_method
    @run_in_green_thread
    def preparePoster(self, path):
        """Pull a still and a length out of a movie, off the GUI thread."""
        # Stamped BEFORE the decode, so a refusal is recorded against the
        # bytes that were actually read. A download can finish while the
        # generator is working, and a stamp taken afterwards would pin the
        # truncated file's verdict onto the complete one.
        stamp = self._fileStamp(path)
        # decoding blocks: in a thread, not in this green thread (the reactor thread: SIP, DNS lookups)
        image = wait_for_thread(poster_image, path)
        duration = wait_for_thread(movie_duration, path)
        if image is None and not duration:
            # Neither a frame nor a length: this is what a file
            # AVFoundation cannot open looks like from here, whatever its
            # extension promised -- and equally what one that is only
            # half downloaded looks like. Hand it back to the ordinary
            # open-it-outside rule, remembering the verdict against these
            # bytes so the rest of the file gets its own answer.
            forget_movie(path)
            self._disownMovie(path, stamp)
            return
        self._applyPoster(path, image, duration or 0.0)

    @objc.python_method
    @run_in_gui_thread
    def _disownMovie(self, path, stamp):
        """Take the player back off a file that turned out unplayable.

        `stamp` is what the file looked like when it was decoded, not
        what it looks like now: every bubble showing it refuses the same
        bytes, and the ones that were read are the ones the verdict is
        about.
        """
        if self.messageListView is None:
            return
        changed = False
        for view in self.messageListView.subviews():
            if getattr(view, 'video_path', None) != path:
                continue
            # Whatever was started on the strength of it stops with it.
            # The play key goes live the moment video_path is set, which
            # is well before the poster comes back, so a large file can
            # easily be pressed during the decode -- and a player left
            # running on a file we have just decided we cannot play holds
            # it open for the rest of the session, in a bubble whose
            # transport is about to disappear from under it.
            VideoPlayback().stop_for_key(str(getattr(view, 'msgid', '') or ''))
            view.noteVideoState(False, 0.0, 0.0, 0.0, False)
            view.video_path = None
            view.video_refused = stamp
            view.video_duration = 0.0
            view.audio_duration = 0.0
            view.invalidateLayout()
            changed = True
        if changed:
            BlinkLogger().log_info(
                'No player for %s: AVFoundation opened neither a frame nor '
                'a duration; it opens outside Blink instead'
                % os.path.basename(str(path)))
            self.messageListView.layoutMessages()

    @objc.python_method
    @run_in_gui_thread
    def _applyPoster(self, path, image, duration):
        """Hand the still to every bubble showing that movie.

        Into `media_image`, which is what makes this worth doing: from
        there every rule the transcript already has about sizing a
        photograph, fitting it to the bubble, cropping it into a grid
        cell and dragging it to the Finder applies to a movie without
        being written a second time.
        """
        if self.messageListView is None:
            return
        changed = False
        for view in self.messageListView.subviews():
            if getattr(view, 'video_path', None) != path:
                continue
            touched = False
            if image is not None and view.media_image is None:
                view.media_image = image
                view.media_natural_size = image.size()
                touched = True
            elif image is None and not view.video_no_poster:
                # The generator has answered, and the answer was no. The
                # bubble reserves its own well now -- it could not do so
                # before without flashing one under every movie that was
                # about to get a perfectly good poster.
                view.video_no_poster = True
                touched = True
            if duration:
                # The container's length wins over the envelope's. This
                # one was measured from the very file that is about to be
                # played; a bar scaled to a number that came from
                # somewhere else seeks to the wrong place all the way
                # along, and is worst at the end.
                view.video_duration = duration
                view.audio_duration = duration
                touched = True
            if touched:
                view.invalidateLayout()
                changed = True
                if image is not None:
                    self._refreshQuotesOf(getattr(view, 'msgid', None))
        if changed:
            BlinkLogger().log_info('Poster attached to %s'
                                   % os.path.basename(str(path)))
            self.messageListView.layoutMessages()

    @objc.python_method
    def _recordingMetadata(self, meta):
        """The waveform message that belongs to this transfer, if it came."""
        transfer_id = meta.get('transfer_id') if isinstance(meta, dict) else None
        if not transfer_id or not hasattr(self.delegate, 'audio_metadata_for'):
            return None
        return self.delegate.audio_metadata_for(transfer_id)

    @objc.python_method
    def _mediaLabel(self, meta):
        """The caption set on this transfer, if any."""
        transfer_id = meta.get('transfer_id') if isinstance(meta, dict) else None
        if not transfer_id or not hasattr(self.delegate, 'media_label_for'):
            return None
        return self.delegate.media_label_for(transfer_id)

    @objc.python_method
    @run_in_gui_thread
    def applyMediaLabel(self, transfer_id, label):
        """Show (or take away) a caption set after its bubble was built.

        On the GUI thread for the same reason as applyAudioMetadata: the
        caption arrives on its own SIP message.
        """
        if self.messageListView is None:
            return
        transfer_id = str(transfer_id)
        label = label or None
        changed = False
        for view in self.messageListView.subviews():
            meta = getattr(view, 'transfer_meta', None)
            if not isinstance(meta, dict) or str(meta.get('transfer_id') or '') != transfer_id:
                continue
            if getattr(view, 'caption', None) == label:
                continue
            view.caption = label
            view.invalidateLayout()
            changed = True
        if changed:
            self.messageListView.layoutMessages()

    @objc.python_method
    def canEditCaption(self, msgid):
        """Whether Edit Caption is offered on this bubble.

        Only on a picture or a movie this account sent, that has a transfer
        id to key the caption on, in a conversation whose controller can
        send the label. A received file's caption is the sender's to set.
        """
        if self.messageListView is None or not hasattr(self.delegate, 'send_media_label'):
            return False
        # A bubble asks about itself while it is being measured, which can
        # be before it is in the index; it passes itself for that reason.
        if isinstance(msgid, (str, bytes)):
            bubble = self.messageListView.viewForMessageId_(str(msgid))
        else:
            bubble = msgid
        if str(getattr(bubble, 'direction', '') or '') != 'outgoing':
            return False
        meta = getattr(bubble, 'transfer_meta', None)
        if not isinstance(meta, dict) or not meta.get('transfer_id'):
            return False
        if getattr(bubble, 'transfer_failed', False):
            return False
        return self.messageCategory(bubble) in ('image', 'video')

    @objc.python_method
    def bubbleDidRequestEditCaption(self, msgid):
        """Ask for the new caption and send it."""
        if not self.canEditCaption(msgid):
            return
        bubble = self.messageListView.viewForMessageId_(str(msgid))
        meta = bubble.transfer_meta
        current = getattr(bubble, 'caption', None) or ''
        try:
            from AppKit import NSScrollView, NSTextView, NSBezelBorder
            alert = NSAlert.alloc().init()
            try:
                from Avatars import avatar_image
                peer, icon_path = self._peerIdentity()
                avatar = avatar_image(icon_path, peer, 64.0)
                if avatar is not None:
                    alert.setIcon_(avatar)
            except Exception:
                pass
            alert.setMessageText_(NSLocalizedString("Edit caption", "Window title"))
            name = display_name(meta) or meta.get('filename')
            if name:
                alert.setInformativeText_(name)
            alert.addButtonWithTitle_(NSLocalizedString("Save", "Button"))
            alert.addButtonWithTitle_(NSLocalizedString("Cancel", "Button"))

            # Several lines, as on mobile: a caption is a sentence or two,
            # and Return inserts a line rather than dismissing the panel.
            scroll = NSScrollView.alloc().initWithFrame_(NSMakeRect(0, 0, 320, 88))
            scroll.setBorderType_(NSBezelBorder)
            scroll.setHasVerticalScroller_(True)
            scroll.setHasHorizontalScroller_(False)
            size = scroll.contentSize()
            text = NSTextView.alloc().initWithFrame_(NSMakeRect(0, 0, size.width, size.height))
            text.setMinSize_((0.0, size.height))
            text.setMaxSize_((1.0e7, 1.0e7))
            text.setVerticallyResizable_(True)
            text.setHorizontallyResizable_(False)
            text.textContainer().setWidthTracksTextView_(True)
            text.setRichText_(False)
            text.setFont_(NSFont.systemFontOfSize_(13.0))
            try:
                text.setAutomaticQuoteSubstitutionEnabled_(False)
            except Exception:
                pass
            text.setString_(current)
            scroll.setDocumentView_(text)
            alert.setAccessoryView_(scroll)
            alert.layout()
            alert.window().setInitialFirstResponder_(text)
            # Caret after the existing caption, so editing carries on from it.
            text.setSelectedRange_((len(current), 0))

            if alert.runModal() != 1000:        # NSAlertFirstButtonReturn
                return
            label = str(text.string() or '').strip()
        except Exception as e:
            BlinkLogger().log_error('Cannot ask for the caption of %s: %s' % (msgid, e))
            return
        if label == current.strip():
            return
        self.delegate.send_media_label(meta['transfer_id'], label)

    @objc.python_method
    @run_in_gui_thread
    def applyAudioMetadata(self, transfer_id, recording):
        """Attach a waveform that arrived after its bubble was built.

        The ordinary case on a live exchange: the transfer lands, the
        bubble is drawn, and the waveform follows a moment later on its
        own message.

        On the GUI thread like every other apply* here, and for the same
        reason: the waveform arrives on its own SIP message, so this is
        entered from the notification greenlet, and relaying out the
        transcript from there resizes views off the main thread -- which
        AppKit does not report, it aborts the process on
        ``!view->_hasCachedVisibleRect``.
        """
        if self.messageListView is None:
            return
        transfer_id = str(transfer_id)
        changed = False
        for view in self.messageListView.subviews():
            meta = getattr(view, 'transfer_meta', None)
            if not isinstance(meta, dict) or str(meta.get('transfer_id') or '') != transfer_id:
                continue
            view.audio_peaks = recording.get('peaks') or view.audio_peaks
            view.audio_spectrum = recording.get('spectrum') or view.audio_spectrum
            view.invalidateLayout()
            changed = True
        if changed:
            BlinkLogger().log_info('Waveform attached to transfer %s' % transfer_id)
            self.messageListView.layoutMessages()

    @objc.python_method
    @run_in_green_thread
    def measureWaveform(self, path):
        """Measure a waveform off the GUI thread (and off the reactor's), then show it."""
        peaks = wait_for_thread(derive_peaks, path)
        if peaks:
            self._applyMeasuredWaveform(path, peaks)

    @objc.python_method
    @run_in_gui_thread
    def _applyMeasuredWaveform(self, path, peaks):
        """Hand a measured waveform to every bubble playing that file."""
        if self.messageListView is None:
            return
        changed = False
        for view in self.messageListView.subviews():
            if getattr(view, 'audio_path', None) != path:
                continue
            view.audio_peaks = peaks
            view.invalidateLayout()
            changed = True
        if changed:
            self.messageListView.layoutMessages()

    @objc.python_method
    def _logAudioEnvelope(self, meta):
        """What the recording's envelope actually carries.

        The waveform, the meters and the spectrum are all drawn from
        fields the SENDER puts in the envelope, and a recording that
        arrives without them draws a plain bar and looks exactly like a
        build that did not pick up the change. One line settles which.
        """
        peaks = meta.get('peaks') if isinstance(meta, dict) else None
        left = right = 0
        if isinstance(peaks, dict):
            for key, name in (('l', 'left'), ('r', 'right')):
                value = peaks.get(key)
                if isinstance(value, (list, tuple)):
                    if key == 'l':
                        left = len(value)
                    else:
                        right = len(value)
        spectrum = meta.get('spectrum') if isinstance(meta, dict) else None
        if isinstance(spectrum, str):
            frames = 'string(%d chars)' % len(spectrum)
        elif isinstance(spectrum, dict):
            frames = '%s frames x %s bands' % (spectrum.get('count'),
                                               spectrum.get('bands'))
        else:
            frames = 'none'
        # What each of the three visualisations will actually be able to
        # draw, rather than only what is in the envelope: "peaks l=0" and
        # "no waveform" are the same fact, but only one of them is
        # obviously an answer.
        draws = []
        if left or right:
            draws.append('waveform=%s (from the sender)'
                         % ('both sides' if left and right else 'one side'))
        else:
            # Not "NONE": the file is measured here when the sender ships
            # nothing, so the honest answer is that it is being worked out.
            draws.append('waveform=measuring it here')
        draws.append('meters=%s' % ('yes' if (left or right) else 'from the measurement'))
        draws.append('spectrum=%s' % ('yes' if frames != 'none'
                                      else 'NONE (only call recordings carry one)'))
        BlinkLogger().log_info(
            'Recording %s: duration=%s peaks l=%d r=%d spectrum=%s -> %s'
            % (meta.get('filename'), meta.get('duration'), left, right, frames,
               ', '.join(draws)))
        # At info, not debug. "The sender has the data and the desktop does
        # not" is answered by exactly one fact -- which keys survived the
        # trip -- and it is worth a line in the ordinary log to see it.
        BlinkLogger().log_info(
            'Recording %s envelope: %s'
            % (meta.get('filename'),
               ','.join(sorted(meta)) if isinstance(meta, dict) else '-'))

    @objc.python_method
    def bubbleDidRequestPlayPause(self, msgid):
        """Play or pause a recording, fetching it first if it is not here."""
        if self.messageListView is None or not msgid:
            return
        bubble = self.messageListView.viewForMessageId_(str(msgid))
        if bubble is None:
            return
        movie = getattr(bubble, 'video_path', None)
        if movie:
            # One player at a time across both kinds. They share the
            # speakers and they share the transport row, so a movie
            # starting has to silence a recording for the same reason a
            # second recording does -- and the key that stopped it has to
            # be the one the user just pressed.
            AudioPlayback().stop()
            playing = VideoPlayback().toggle(movie, str(msgid))
            BlinkLogger().log_info('Play %s: %s (movie %s)'
                                   % (msgid, 'playing' if playing else 'paused',
                                      movie))
            self._refreshAudioBubbles()
            if playing:
                self.startAudioTimer()
            return
        path = getattr(bubble, 'audio_path', None)
        if not path:
            # Not on disc yet. Fetch it, and play when it lands --
            # _deliverTransfer comes back here once audio_path is set.
            self.fetchMediaForBubble(bubble, force=True, open_when_ready=True)
            return
        # Said on every press, not only the first time the bubble was
        # built: by the time anyone wonders why a recording draws a plain
        # bar instead of a waveform, the line from bubble construction has
        # long scrolled away.
        self._logAudioEnvelope(getattr(bubble, 'transfer_meta', None) or {})
        VideoPlayback().stop()
        playing = AudioPlayback().toggle(path, str(msgid))
        BlinkLogger().log_info('Play %s: %s (file %s)'
                               % (msgid, 'playing' if playing else 'paused', path))
        self._refreshAudioBubbles()
        if playing:
            self.startAudioTimer()

    @objc.python_method
    def bubbleDidRequestSeek(self, msgid, fraction):
        """Scrub a recording. Loads it first if it is not the current one."""
        if self.messageListView is None or not msgid:
            return
        bubble = self.messageListView.viewForMessageId_(str(msgid))
        if bubble is None:
            return
        movie = getattr(bubble, 'video_path', None)
        if movie:
            movies = VideoPlayback()
            key = str(msgid)
            # Scrubbing a clip that is not loaded is still a request to go
            # to that point in it, so it is loaded and left paused there
            # rather than ignored -- the recording's rule, unchanged.
            if not movies.is_current(key) and not movies.load(movie, key):
                BlinkLogger().log_info('Seek %s to %.1f%%: the movie would not load'
                                       % (key, fraction * 100))
                return
            movies.seek(fraction, key,
                        fallback=getattr(bubble, 'video_duration', 0.0) or 0.0)
            self._refreshAudioBubbles()
            return
        path = getattr(bubble, 'audio_path', None)
        if not path:
            return
        player = AudioPlayback()
        key = str(msgid)
        # Scrubbing a recording that is not loaded is still a request to
        # go to that point in it, so it is loaded and left paused there
        # rather than ignored.
        if not player.is_current(key) and not player.load(path, key):
            BlinkLogger().log_info('Seek %s to %.1f%%: the file would not load'
                                   % (key, fraction * 100))
            return
        # The envelope's length is the fallback: a recording AVAudioPlayer
        # will play but cannot measure used to make seeking impossible,
        # because the target time is a fraction OF the duration.
        fallback = getattr(bubble, 'audio_duration', 0.0) or 0.0
        before = player.position(key)
        ok = player.seek(fraction, key, fallback=fallback)
        BlinkLogger().log_info(
            'Seek %s to %.1f%%: %s (%.1fs -> %.1fs of %.1fs, player-duration=%.1fs)'
            % (key, fraction * 100, 'ok' if ok else 'REFUSED', before,
               player.position(key), player.duration(key) or fallback,
               player.duration(key)))
        self._refreshAudioBubbles()

    @objc.python_method
    def startAudioTimer(self):
        """Advance the playing bubble while something is playing."""
        if self._audio_timer is not None:
            return
        self._audio_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            AUDIO_TICK_SECONDS, self, "audioTimer:", None, True)

    @objc.python_method
    def stopAudioTimer(self):
        if self._audio_timer is not None:
            try:
                self._audio_timer.invalidate()
            except Exception:
                pass
            self._audio_timer = None

    def audioTimer_(self, timer):
        self._refreshAudioBubbles()
        if not AudioPlayback().is_playing() and not VideoPlayback().is_playing():
            # Nothing is playing any more -- it finished, or another
            # conversation took the player. An idle transcript does no work.
            self.stopAudioTimer()

    @objc.python_method
    def _logAudioState(self, key, player, position, duration, progress):
        """One line a second while a recording plays.

        Throttled to the second because the timer runs ten times faster
        than that, and a log that scrolls its own context away is no use
        for the thing it exists to diagnose.
        """
        second = int(position)
        if self._audio_logged == (key, second):
            return
        self._audio_logged = (key, second)
        BlinkLogger().log_debug(
            'Audio %s: %s %.1f/%.1fs (%.1f%%) player-duration=%.1f'
            % (key, 'playing' if player.is_playing(key) else 'paused',
               position, duration, progress * 100, player.duration(key)))

    @objc.python_method
    def _stopOwnPlayback(self):
        """Stop the player if the clip belongs to this conversation."""
        if self.messageListView is None:
            return
        for player in (AudioPlayback(), VideoPlayback()):
            key = player.current_key()
            if not key:
                continue
            if self.messageListView.viewForMessageId_(str(key)) is not None:
                player.stop()

    @objc.python_method
    def _refreshAudioBubbles(self):
        """Point every player bubble at the truth and redraw what moved."""
        if self.messageListView is None:
            return
        player = AudioPlayback()
        movies = VideoPlayback()
        for view in self.messageListView.subviews():
            key = str(getattr(view, 'msgid', '') or '')
            if getattr(view, 'video_path', None):
                # A movie carries the picture as well as the numbers, so
                # it is told whether it is the current clip rather than
                # left to ask: the bubble that owns the player holds the
                # layer, and every other one falls back to its poster.
                if movies.is_current(key):
                    position = movies.position(key)
                    duration = movies.duration(key) or view.audio_duration or 0.0
                    progress = (position / duration) if duration > 0 else 0.0
                    view.noteVideoState(movies.is_playing(key), position, duration,
                                        min(max(progress, 0.0), 1.0), True)
                else:
                    view.noteVideoState(False, 0.0, view.audio_duration, 0.0, False)
                continue
            if not getattr(view, 'audio_path', None):
                continue
            if player.is_current(key):
                # One duration for both the clock and the bar. They used to
                # disagree: the clock fell back to the envelope's duration
                # when AVAudioPlayer reported none, but the bar took its
                # fraction straight from the player -- so a file whose
                # length the player cannot work out played with a correct
                # clock and a bar frozen at zero.
                position = player.position(key)
                duration = player.duration(key) or view.audio_duration or 0.0
                progress = (position / duration) if duration > 0 else 0.0
                view.noteAudioState(player.is_playing(key), position, duration,
                                    min(max(progress, 0.0), 1.0))
                self._logAudioState(key, player, position, duration, progress)
            elif view.audio_playing or view.audio_progress:
                # Another recording took the player: this one goes back to
                # rest rather than freezing mid-bar.
                view.noteAudioState(False, 0.0, view.audio_duration, 0.0)

    @objc.python_method
    def bubbleDidRequestReply(self, msgid):
        """Put the composer into reply mode against this message."""
        if not hasattr(self.delegate, 'begin_reply_to_message'):
            return
        sender, text, from_self = self.quoteForMessage(msgid)
        try:
            original = (self.messageListView.viewForMessageId_(str(msgid))
                        if self.messageListView is not None else None)
            if original is not None:
                image, label = self._quoteMediaFromBubble(original)
                if image is not None:
                    text = label
        except Exception as e:
            BlinkLogger().log_error('Quote thumbnail for %s failed: %r' % (msgid, e))
        self.delegate.begin_reply_to_message(msgid, sender, text, from_self)

    @objc.python_method
    def bubbleDidRequestInfo(self, msgid):
        """Open the info panel for one message.

        What the bubble knows is read now; what the database knows is read
        off the GUI thread, and the panel opens when it comes back.
        """
        if not msgid:
            return
        msgid = str(msgid)
        if hasattr(self.delegate, 'fetch_message_details'):
            self.delegate.fetch_message_details(msgid, self._messageDetailsArrived)
        else:
            self._messageDetailsArrived(msgid, {})

    @objc.python_method
    def _messageDetailsArrived(self, msgid, details):
        bubble = None
        if self.messageListView is not None:
            bubble = self.messageListView.viewForMessageId_(str(msgid))
        try:
            title, sections = self._messageInfoSections(msgid, bubble, details or {})
        except Exception as e:
            BlinkLogger().log_error('Cannot describe message %s: %s' % (msgid, e))
            return
        from MessageDetailsPanel import show_detail_sections
        window = None
        try:
            window = self.outputView.window()
        except Exception:
            pass
        show_detail_sections(NSLocalizedString("Message Info", "Window title"),
                             title, sections, window)

    @objc.python_method
    def _messageInfoSections(self, msgid, bubble, details):
        """(title, [(heading, [(label, value)])]) for the info panel."""
        import json

        def text(value):
            if value is None or value == '':
                return ''
            if isinstance(value, bool):
                return NSLocalizedString("Yes", "Label") if value else NSLocalizedString("No", "Label")
            if isinstance(value, (dict, list)):
                try:
                    return json.dumps(value, indent=1, sort_keys=True, default=str)
                except Exception:
                    return str(value)
            return str(value)

        rows = details.get('rows') or []
        row = rows[0] if rows else {}
        live = details.get('live') or {}
        meta = getattr(bubble, 'transfer_meta', None) if bubble is not None else None

        direction = (getattr(bubble, 'direction', None) if bubble is not None else None) \
            or row.get('direction')
        outgoing = direction == 'outgoing'

        # -- the message -------------------------------------------------
        message = [(NSLocalizedString("ID", "Message info"), msgid)]
        message.append((NSLocalizedString("Direction", "Message info"),
                        {'incoming': NSLocalizedString("Incoming", "Message info"),
                         'outgoing': NSLocalizedString("Outgoing", "Message info")}.get(direction, text(direction))))
        if bubble is not None:
            sender = (NSLocalizedString("You", "Label") if outgoing
                      else (getattr(bubble, 'sender_label', None)
                            or getattr(bubble, 'avatar_name', None)))
            message.append((NSLocalizedString("From", "Message info"), text(sender)))
        message.append((NSLocalizedString("Time", "Message info"),
                        text(row.get('time')
                             or (getattr(bubble, 'message_timestamp', None) if bubble is not None else None))))
        message.append((NSLocalizedString("Sender timestamp", "Message info"), text(row.get('cpim_timestamp'))))
        message.append((NSLocalizedString("Content type", "Message info"),
                        text(row.get('content_type') or live.get('content_type'))))
        if bubble is not None:
            message.append((NSLocalizedString("Category", "Message info"), text(self.messageCategory(bubble))))
        if row.get('body_length') is not None:
            message.append((NSLocalizedString("Stored size", "Message info"),
                            '%s bytes' % row.get('body_length')))
        encryption = (row.get('encryption') or live.get('encryption')
                      or (getattr(bubble, 'encryption', None) if bubble is not None else None))
        message.append((NSLocalizedString("Encryption", "Message info"), text(encryption)))
        # the PGP keys it was encrypted to: kept from the ciphertext when it was
        # decrypted, or read from the body while it is still armoured
        try:
            from MessageHost import pgp_message_key_ids, pgp_describe_key_ids
            key_ids = row.get('encryption_keys')
            if not key_ids and '-----BEGIN PGP MESSAGE-----' in str(row.get('body') or ''):
                key_ids = pgp_message_key_ids(row.get('body'))
            if key_ids:
                message.append((NSLocalizedString("Encrypted to", "Message info"), pgp_describe_key_ids(key_ids)))
        except Exception:
            pass
        if row.get('private') not in (None, '', '0', 0, 'False'):
            message.append((NSLocalizedString("Private", "Message info"), text(row.get('private'))))
        if bubble is not None and getattr(bubble, 'caption', None):
            message.append((NSLocalizedString("Caption", "Message info"), text(bubble.caption)))

        # -- delivery ----------------------------------------------------
        delivery = []
        # One status. The bubble, the stored row and the open session all
        # hold one, and they agree unless something failed to update one of
        # them -- so the others are shown only when they disagree, which is
        # exactly when they are worth reading.
        shown = text(getattr(bubble, 'state', None)) if bubble is not None else ''
        stored = text(row.get('status'))
        session = text(live.get('status')) if live else ''
        status = stored or shown or session
        delivery.append((NSLocalizedString("Status", "Message info"), status))
        if shown and shown != status:
            delivery.append((NSLocalizedString("Shown as", "Message info"), shown))
        if session and session != status:
            delivery.append((NSLocalizedString("Session status", "Message info"), session))
        failure = live.get('failure_reason') or row.get('failure_reason')
        if failure:
            delivery.append((NSLocalizedString("Last failure", "Message info"), text(failure)))
        if live:
            if live.get('queued'):
                delivery.append((NSLocalizedString("In send queue", "Message info"), text(True)))
            if live.get('attempts'):
                delivery.append((NSLocalizedString("Attempts refused", "Message info"),
                                 text(live.get('attempts'))))
            if live.get('next_attempt'):
                import time as _time
                wait = max(0, int(live.get('next_attempt') - _time.time()))
                delivery.append((NSLocalizedString("Next attempt", "Message info"),
                                 NSLocalizedString("in %ds", "Message info") % wait))
            delivery.append((NSLocalizedString("PJSIP id", "Message info"), text(live.get('pjsip_id'))))
        if not outgoing and 'read' in row:
            delivery.append((NSLocalizedString("Read", "Message info"), text(bool(row.get('read')))))
        if row.get('deleted'):
            delivery.append((NSLocalizedString("Deleted", "Message info"), text(row.get('deleted'))))

        # -- replies -----------------------------------------------------
        replies_section = []
        reply_to = details.get('reply_to') or (getattr(bubble, 'reply_to', None) if bubble is not None else None)
        if reply_to:
            quoted = ''
            if bubble is not None and getattr(bubble, 'reply_text', None):
                quoted = ' \u2014 %s' % bubble.reply_text[:80]
            replies_section.append((NSLocalizedString("Reply to", "Message info"), '%s%s' % (reply_to, quoted)))
        replies = set(details.get('replies_live') or ())
        for link in details.get('replies') or ():
            replies.add(link.get('reply_id'))
        if self.messageListView is not None:
            for view in self.messageListView.subviews():
                if str(getattr(view, 'reply_to', None) or '') == msgid and getattr(view, 'msgid', None):
                    replies.add(str(view.msgid))
        replies.discard(None)
        if replies:
            replies_section.append((NSLocalizedString("Replies", "Message info"),
                                    '%d: %s' % (len(replies), '\n'.join(sorted(replies)))))

        # -- file transfer -----------------------------------------------
        transfer = []
        if isinstance(meta, dict):
            from urllib.parse import unquote
            for key in sorted(meta):
                value = meta[key]
                if isinstance(value, str) and value.lower().startswith(('http%3a', 'https%3a')):
                    # Mobile sends the URL percent-encoded as a whole.
                    value = unquote(value)
                transfer.append((key, text(value)))
            path = getattr(bubble, 'media_path', None)
            if not path:
                try:
                    account, peer = self._transferPeers()
                    path = FileTransferCache().local_file(meta, account, peer)
                except Exception:
                    path = None
            transfer.append((NSLocalizedString("Local file", "Message info"),
                             text(path) or NSLocalizedString("Not downloaded", "Message info")))
            try:
                failure = FileTransferCache().failure(meta)
            except Exception:
                failure = None
            transfer.append((NSLocalizedString("Download failure", "Message info"), text(failure)))
            transfer.append((NSLocalizedString("Encrypted file", "Message info"), text(bool(is_encrypted(meta)))))

        # -- location ----------------------------------------------------
        location = []
        if bubble is not None and getattr(bubble, 'location_latitude', None) is not None:
            location.append((NSLocalizedString("Latitude", "Message info"), text(bubble.location_latitude)))
            location.append((NSLocalizedString("Longitude", "Message info"), text(bubble.location_longitude)))
            track = getattr(bubble, 'location_track', None) or []
            if track:
                location.append((NSLocalizedString("Track points", "Message info"), text(len(track))))

        # -- storage -----------------------------------------------------
        storage = []
        if not rows:
            storage.append((NSLocalizedString("Stored", "Message info"),
                            details.get('error') or NSLocalizedString("Not in history", "Message info")))
        elif len(rows) > 1:
            storage.append((NSLocalizedString("Stored rows", "Message info"), text(len(rows))))
        for label, key in ((NSLocalizedString("Local URI", "Message info"), 'local_uri'),
                           (NSLocalizedString("Remote URI", "Message info"), 'remote_uri'),
                           (NSLocalizedString("CPIM From", "Message info"), 'cpim_from'),
                           (NSLocalizedString("CPIM To", "Message info"), 'cpim_to'),
                           (NSLocalizedString("SIP Call-ID", "Message info"), 'sip_callid'),
                           (NSLocalizedString("Journal id", "Message info"), 'journal_id'),
                           (NSLocalizedString("UUID", "Message info"), 'uuid'),
                           (NSLocalizedString("Related to", "Message info"), 'related_msg_id'),
                           (NSLocalizedString("Related action", "Message info"), 'related_action'),
                           (NSLocalizedString("Stored category", "Message info"), 'category')):
            storage.append((label, text(row.get(key))))
        stored_meta = row.get('metadata')
        if stored_meta:
            try:
                stored_meta = json.loads(stored_meta)
            except Exception:
                pass
            storage.append((NSLocalizedString("Metadata", "Message info"), text(stored_meta)))

        related = []
        for item in details.get('related') or ():
            related.append((text(item.get('related_action') or item.get('content_type')),
                            '%s  %s  %s' % (item.get('msgid'), item.get('direction') or '',
                                            item.get('time') or '')))

        sections = [(NSLocalizedString("Message", "Message info section"), message)]
        if outgoing:
            sections.append((NSLocalizedString("Delivery", "Message info section"), delivery))
        sections.append((NSLocalizedString("Replies", "Message info section"), replies_section))
        if transfer:
            sections.append((NSLocalizedString("File transfer", "Message info section"), transfer))
        if location:
            sections.append((NSLocalizedString("Location", "Message info section"), location))
        sections.append((NSLocalizedString("Storage", "Message info section"), storage))
        if related:
            sections.append((NSLocalizedString("Related messages", "Message info section"), related))

        title = ''
        if bubble is not None:
            if isinstance(meta, dict):
                title = display_name(meta)
            else:
                title = quote_digest(getattr(bubble, 'content', None),
                                     getattr(bubble, 'is_html', False)) or ''
        if len(title) > 60:
            title = title[:60].rstrip() + '\u2026'
        return title or NSLocalizedString("Message", "Label"), sections

    @objc.python_method
    def bubbleDidRequestReveal(self, msgid):
        """Scroll to the message a quote refers to and flash it.

        The flash matters more than the scroll: the original is often
        already on screen a few bubbles up, and a jump that moves nothing
        looks like the click was ignored.
        """
        if self.messageListView is None or not msgid:
            return
        msgid = str(msgid)
        if self.messageListView.viewForMessageId_(msgid) is None:
            BlinkLogger().log_info('Message %s is not in the loaded range' % msgid)
            return
        self.scrollToId(msgid)
        self._setBubbleFlag(msgid, 'found', True)
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            REVEAL_FLASH_SECONDS, self, "clearRevealFlash:", msgid, False)

    def clearRevealFlash_(self, timer):
        try:
            self._setBubbleFlag(str(timer.userInfo()), 'found', False)
        except Exception:
            pass

    # -- replies -----------------------------------------------------------

    @objc.python_method
    def quoteForMessage(self, msgid):
        """(sender, digest, from_self) describing one message, for a quote.

        Read from the bubble when the message is on screen and from
        history when it is not: a reply outlives the page it was written
        on, and a quote that vanishes because the conversation was
        scrolled is worse than no quote at all.
        """
        bubble = None
        if self.messageListView is not None and msgid:
            bubble = self.messageListView.viewForMessageId_(str(msgid))
        if bubble is not None:
            return (self._quoteSender(bubble),
                    quote_digest(getattr(bubble, 'content', None),
                                 getattr(bubble, 'is_html', False)),
                    getattr(bubble, 'direction', None) == 'outgoing')
        return None, None, False

    @objc.python_method
    def _quoteSender(self, bubble):
        outgoing = getattr(bubble, 'direction', None) == 'outgoing'
        if outgoing:
            return NSLocalizedString("You", "Label")
        return (getattr(bubble, 'sender_label', None)
                or getattr(bubble, 'avatar_name', None)
                or self.contactName())

    @objc.python_method
    def contactName(self):
        """The other party's name, for quote blocks. Display only."""
        from ContactMangler import mangled_name
        uri = getattr(self.delegate, 'remote_uri', None)
        for attr in ('display_name', 'remote_uri'):
            value = getattr(self.delegate, attr, None)
            if value:
                return str(mangled_name(str(value), uri=str(uri or '') or None))
        return NSLocalizedString("Message", "Label")

    @objc.python_method
    def _quoteSourceArrived(self, msgid, row):
        """A history lookup came back: replace the placeholder quotes.

        Every bubble replying to this message is updated, not just the one
        that asked -- several replies to the same original share one
        lookup, and the answer is as good for all of them.
        """
        if self.messageListView is None:
            return
        if row is None:
            # Deleted, or older than anything this device ever stored.
            sender = NSLocalizedString("Message", "Label")
            text = NSLocalizedString("Original message not available", "Label")
            from_self = False
        else:
            from_self = row.get('direction') == 'outgoing'
            sender = (NSLocalizedString("You", "Label") if from_self
                      else self.contactName())
            text = quote_digest(row.get('body'),
                                row.get('content_type') == 'text/html')
        image = None
        try:
            image, label = self._quoteMediaFromRow(row)
            if image is not None:
                text = label
        except Exception as e:
            image = None
            BlinkLogger().log_error('Quote thumbnail for %s failed: %r' % (msgid, e))
        changed = False
        for view in self.messageListView.subviews():
            if str(getattr(view, 'reply_to', None) or '') != str(msgid):
                continue
            view.reply_sender = sender
            view.reply_text = text
            view.reply_from_self = bool(from_self)
            view.reply_image = image
            view.invalidateLayout()
            changed = True
        if changed:
            self.messageListView.layoutMessages()

    @objc.python_method
    def applyReplyLink(self, reply_id, original_id):
        """Attach (or refresh) the quote on a bubble already on screen.

        The link is its own message and usually lands after the reply it
        describes, so this is the ordinary path, not a repair.
        """
        if self.messageListView is None:
            return
        bubble = self.messageListView.viewForMessageId_(str(reply_id))
        if bubble is None:
            BlinkLogger().log_info('[replytrace] reply %s not on screen yet' % reply_id)
            return                      # not loaded; _attachReply will do it
        self._attachReply(bubble, original_id)

    @objc.python_method
    def _attachReply(self, bubble, original_id):
        if not original_id:
            return
        sender, text, from_self = self.quoteForMessage(original_id)
        if text is None:
            # Not in the loaded range. A reply outlives the page it was
            # written on, so the row is fetched rather than the quote
            # being dropped -- with a placeholder in the meantime, because
            # the bubble's height has to be decided now.
            sender = sender or NSLocalizedString("Message", "Label")
            text = NSLocalizedString("Loading the original\u2026", "Label")
            if hasattr(self.delegate, 'fetch_quote_source'):
                self.delegate.fetch_quote_source(str(original_id),
                                                 self._quoteSourceArrived)
        image = None
        try:
            original = None
            if self.messageListView is not None:
                original = self.messageListView.viewForMessageId_(str(original_id))
            if original is not None:
                image, label = self._quoteMediaFromBubble(original)
                if image is not None:
                    text = label
        except Exception as e:
            image = None
            BlinkLogger().log_error('Quote thumbnail for %s failed: %r' % (original_id, e))
        bubble.reply_to = str(original_id)
        bubble.reply_sender = sender
        bubble.reply_text = text
        bubble.reply_from_self = bool(from_self)
        bubble.reply_image = image
        BlinkLogger().log_info('[replytrace] %s %s quotes %s: sender=%r text=%r image=%s shows=%s'
                               % (getattr(bubble, 'direction', None), bubble.msgid, original_id,
                                  sender, (text or '')[:30], image is not None, bubble._showsQuote()))
        bubble.invalidateLayout()
        if self.messageListView is not None:
            self.messageListView.layoutMessages()

    @objc.python_method
    def _quoteThumbnail(self, path):
        """A small decoded copy of a picture on disc, for a quote.

        Through the tile decoder, not an NSImage on the file: the quote is
        drawn out of the same display lists a grid tile is, and a
        file-backed image there is the crash tile() exists to prevent.
        """
        if not path:
            return None
        try:
            return FileTransferCache().tile(path, tile_pixels(MessageBubbleView.QUOTE_THUMB_PIXELS))
        except Exception as e:
            BlinkLogger().log_debug('No quote thumbnail for %s: %s' % (path, e))
            return None

    @objc.python_method
    def _quoteMediaLabel(self, category, caption):
        if caption:
            return ' '.join(caption.split())
        if category == 'video':
            return NSLocalizedString("Video", "Label")
        if category == 'pdf':
            return NSLocalizedString("PDF", "Label")
        return NSLocalizedString("Photo", "Label")

    @objc.python_method
    def _quoteMediaFromBubble(self, original):
        """(thumbnail, text) for quoting a picture or movie on screen.

        (None, None) when it is anything else, or when there is nothing on
        this disc to show yet -- the file name stays the quote then, since
        it is the only thing known about it.
        """
        category = self.messageCategory(original)
        image = None
        if self._isPdf(original):
            # Page one, when the bubble has one to show; its label says PDF
            # rather than Photo.
            if getattr(original, 'pdf_pages', None):
                image = self._quoteThumbnail(getattr(original, 'media_path', None))
            if image is None:
                return None, None
            return image, self._quoteMediaLabel('pdf', getattr(original, 'caption', None))
        if category == 'image':
            image = self._quoteThumbnail(getattr(original, 'media_path', None))
            if image is None:
                image = (getattr(original, 'tile_image', None)
                         or getattr(original, 'media_image', None))
        elif category == 'video':
            # The poster, already decoded when it was generated.
            image = getattr(original, 'media_image', None)
        if image is None:
            return None, None
        return image, self._quoteMediaLabel(category, getattr(original, 'caption', None))

    @objc.python_method
    def _quoteMediaFromRow(self, row):
        """(thumbnail, text) for quoting a stored transfer that is off screen.

        Pictures only: a movie's poster is a decode that has to run off the
        GUI thread, and a quote that fills in later is not worth that.
        """
        body = row.get('body') if row else None
        if not body or file_transfer_category(body) != 'image':
            return None, None
        meta = file_transfer_envelope(body)
        if meta is None:
            return None, None
        account, peer = self._transferPeers()
        image = self._quoteThumbnail(FileTransferCache().local_file(meta, account, peer))
        if image is None:
            return None, None
        return image, self._quoteMediaLabel('image', self._mediaLabel(meta))

    @objc.python_method
    def _refreshQuotesOf(self, msgid):
        """Re-quote every reply to this message, now that it has a picture.

        The original's file usually lands after its replies were drawn --
        it is fetched as it scrolls in -- and the quote would otherwise
        keep the file name it was given in the meantime.
        """
        if self.messageListView is None or not msgid:
            return
        msgid = str(msgid)
        try:
            for view in list(self.messageListView.subviews()):
                if str(getattr(view, 'reply_to', None) or '') == msgid:
                    self._attachReply(view, msgid)
        except Exception as e:
            BlinkLogger().log_error('Refreshing the quotes of %s failed: %r' % (msgid, e))

    # -- rendering ---------------------------------------------------------

    @objc.python_method
    @run_in_gui_thread
    def clear(self):
        self.rendered_messages = []
        self.history_note = ''
        self.last_sender = None
        self._last_sender_key = _UNSET
        self._sender_identities = {}
        self.previous_msgid = ""
        self.messageQueue = []
        if self.messageListView is not None:
            self.messageListView.clearMessages()
        self.updateHistoryChrome()

    @objc.python_method
    @run_in_gui_thread
    def showSystemMessage(self, content, timestamp=None, is_error=False, call_id='0', before=False,
                          msgid=None, direction=None):
        """A note across the transcript.

        With `msgid` the note stands for a stored message of its own (a
        location request, a share stopped): it is drawn under that id, so
        it can be deleted like any message and is drawn once however many
        times history replays it. Without one it is a remark of ours and
        gets a throwaway id.
        """
        deletable = bool(msgid)
        if deletable:
            msgid = str(msgid)
            if self.hasRenderedMessage(msgid):
                return
        else:
            msgid = str(uuid.uuid1())
        self.rendered_messages.append(ChatMessageObject(call_id, msgid, content, False, timestamp))

        bubble = self._newBubble()
        bubble.configure(msgid=msgid,
                         kind=MessageBubbleView.KIND_SYSTEM,
                         content=content,
                         is_error=bool(is_error),
                         timestamp_text=self._format_timestamp(timestamp),
                         expand_smileys=self.expandSmileys)
        if deletable:
            bubble.deletable_note = True
            if direction:
                # What the delete panel reads to offer removing it on the
                # other side too: only for something this account sent.
                bubble.direction = direction
        self._insert(bubble, msgid, before)

    @objc.python_method
    @run_in_gui_thread
    def showMessage(self, call_id, msgid, direction, sender, icon_path, content, timestamp,
                    is_html=False, state='', recipient='', is_private=False, history_entry=False,
                    media_type='chat', encryption=None, before=False):

        # One bubble per message id, always. A message can reach the
        # renderer twice for reasons that have nothing to do with each
        # other -- the server journal replaying, minutes later, a message
        # this device sent and drew at the time; a resend of one that
        # failed -- and the second copy is never something to draw: the id
        # says it is the same message, so what the user would get is the
        # same sentence twice.
        #
        # The bubble already on screen is the one kept. It is the better
        # informed of the two: it carries whatever has been attached to it
        # since -- a file, a reply link, a decrypted body -- none of which
        # the copy arriving now knows about. Only the state is taken from
        # the new copy, and only when it says something: that is how a
        # journalled message brings back a receipt this device never saw.
        #
        # Before the grouping bookkeeping below, which must not count a
        # message that is not going to be drawn: it decides whether the
        # NEXT bubble shows an avatar.
        if msgid and self.hasRenderedMessage(msgid):
            BlinkLogger().log_debug('Message %s is already in the transcript, not drawn again' % msgid)
            if state and state != getattr(self.messageListView.viewForMessageId_(msgid), 'state', ''):
                self.markMessage(msgid, state, is_private)
            return

        # Group by TURN, not by sender string. These are 1:1 conversations,
        # so a run of same-direction messages is by definition one speaker --
        # the avatar appears once and does not come back until the other party
        # replies. Sender strings cannot carry this: history replay derives
        # them from cpim_from, and the same person shows up as a display name
        # on one row and a bare URI on the next, which restarted the run on
        # every message and put an avatar on all of them.
        # A conference has many speakers: there a run is one person's (by sender), not one direction's.
        key = (direction, sender or '') if self._isConferenceTranscript() else direction
        grouped = (getattr(self, '_last_sender_key', _UNSET) == key)
        self._last_sender_key = key
        self.last_sender = sender

        if not history_entry and hasattr(self.delegate, 'isOutputFrameVisible'):
            try:
                if not self.delegate.isOutputFrameVisible():
                    self.delegate.showChatViewWhileVideoActive()
            except AttributeError:
                pass

        self.rendered_messages.append(
            ChatMessageObject(call_id, msgid, content, is_html, timestamp, media_type))

        _t = load_trace_tick()
        label, avatar_name, icon = self._senderIdentity(
            direction, sender, recipient, is_private, icon_path)
        load_trace_bucket('identity', _t)

        _t = load_trace_tick()
        bubble = self._newBubble()
        load_trace_bucket('bubble alloc', _t)

        _t = load_trace_tick()
        bubble.configure(msgid=msgid,
                         kind=MessageBubbleView.KIND_TEXT,
                         direction=direction,
                         sender_label=label,
                         avatar_name=avatar_name,
                         icon_path=None if grouped else icon,
                         content=content,
                         is_html=is_html,
                         timestamp_text=self._format_timestamp(timestamp),
                         message_timestamp=timestamp,
                         state=state or '',
                         is_private=bool(is_private),
                         encryption=encryption,
                         grouped=grouped,
                         expand_smileys=self.expandSmileys)
        load_trace_bucket('configure', _t)

        BlinkLogger().log_debug('bubble %s dir=%s grouped=%s avatar=%s'
                                % (msgid, direction, grouped,
                                   'none' if (grouped or direction == 'outgoing')
                                   else (icon or 'initials')))

        _t = load_trace_tick()
        self._insert(bubble, msgid, before)
        load_trace_bucket('insert', _t)

        if hasattr(self.delegate, "chatViewDidGetNewMessage_"):
            self.delegate.chatViewDidGetNewMessage_(self)

        self.previous_msgid = msgid

    @objc.python_method
    @run_in_gui_thread
    def showLocationMessage(self, call_id, msgid, direction, sender, icon_path, latitude, longitude,
                            accuracy, maps_url, timestamp, state='', is_private=False,
                            history_entry=False, encryption=None, before=False,
                            destination=None, status_text=None, track=None,
                            point_timestamp=None):
        """A location bubble with the same map the old window drew.

        The bubble is created through showMessage so it inherits grouping,
        avatars, ticks and the header, then switched to KIND_LOCATION and
        given its coordinates -- which is what makes MessageBubbleView
        reserve the map frame and draw the tile grid.
        """
        body = location_summary(latitude, longitude, accuracy=accuracy,
                                maps_url=maps_url, status_text=status_text,
                                destination=destination)
        if body is None:
            BlinkLogger().log_debug('Location message %s has no usable coordinates' % msgid)
            return

        self.showMessage(call_id, msgid, direction, sender, icon_path, body, timestamp,
                         is_html=False, state=state, is_private=is_private,
                         history_entry=history_entry, encryption=encryption, before=before)

        # The parts are kept on the bubble so a later trail tick or status
        # line re-renders the caption instead of appending to it, and so the
        # map can be redrawn as tiles arrive.
        bubble = self._locationBubble(msgid)
        if bubble is not None:
            # The trail comes from the stored row on a reload and is
            # empty for a tick arriving live; either way the bubble starts
            # with at least the position it was given, so a share that was
            # only ever one point still scrubs consistently with one that
            # grew into a track.
            points = list(track or [])
            bubble.location_track = points
            bubble.location_index = None
            bubble.location_ended = bool(status_text)
            bubble.configure(kind=MessageBubbleView.KIND_LOCATION,
                             location_latitude=latitude,
                             location_longitude=longitude,
                             location_accuracy=accuracy,
                             location_maps_url=maps_url,
                             location_destination=destination,
                             location_status=status_text)
            if not points:
                bubble.appendLocationPoint(latitude, longitude, accuracy, point_timestamp)
            else:
                bubble._syncTrackSlider()
            # It is a map NOW, and it was a text bubble when the filter
            # last saw it. See _refreshBubbleFilter.
            self._refreshBubbleFilter(bubble)
            self.messageListView.layoutMessages()

    @objc.python_method
    @run_in_gui_thread
    def showCallMessage(self, call_id, msgid, direction, sender, icon_path, record,
                        timestamp, state='', is_private=False, history_entry=False,
                        encryption=None, before=False):
        """A call, drawn as a call rather than as a sentence about one.

        Built through showMessage so it inherits everything a bubble gets
        for free -- grouping, the avatar, the header, the date rules it
        falls between -- and then switched to KIND_CALL, which is what
        makes the bubble draw the record instead of the line.

        The line is still handed to showMessage and still kept on the
        bubble: it is what the transcript filter searches, what Copy puts
        on the pasteboard, and what anything that only has room for one
        line reads. The bubble draws from the record; everything else
        reads the line.
        """
        summary = call_summary(record, self._callDeviceId())
        if summary is None:
            BlinkLogger().log_debug('Call %s has no record we can describe' % msgid)
            return

        # Already drawn. showMessage would keep the bubble that is up and
        # drop this copy, which for a call is the wrong half to keep: the
        # copy is the later view of the same call. Merged instead, so a
        # replay after the server has corrected a duration does not leave
        # the transcript saying what was known while it was still ringing.
        if self.hasRenderedMessage(msgid):
            self.updateCallMessage(msgid, record)
            return

        self.showMessage(call_id, msgid, direction, sender, icon_path, summary, timestamp,
                         is_html=False, state=state, is_private=is_private,
                         history_entry=history_entry, encryption=encryption, before=before,
                         media_type=dominant_media(
                             (record.get('local') or {}).get('streams')
                             or record.get('media')))

        bubble = self._bubbleFor(msgid)
        if bubble is not None:
            bubble.call_device_id = self._callDeviceId()
            bubble.configure(kind=MessageBubbleView.KIND_CALL,
                             call_record=record)
            # It is a call NOW, and it was a text bubble when the filter
            # last saw it. See _refreshBubbleFilter.
            self._refreshBubbleFilter(bubble)
            self.messageListView.layoutMessages()

    @objc.python_method
    @run_in_gui_thread
    def updateCallMessage(self, msgid, record):
        """A better-informed view of a call already on screen.

        The server's copy of a call this device only half saw, or another
        device's report of one it answered: a call this device recorded as
        missed and the phone then answered stops being missed while the
        user is looking at it, instead of on the next replay.

        Merged with merge_call_records, the same function the row itself is
        merged with, and against the record the bubble is already holding:
        the transcript and the database then agree about the call without
        the transcript having to go and read the row back.
        """
        bubble = self._bubbleFor(msgid)
        if bubble is None or getattr(bubble, 'kind', None) != MessageBubbleView.KIND_CALL:
            return
        merged = merge_call_records(bubble.call_record, record) or record
        summary = call_summary(merged, self._callDeviceId())
        if summary is None:
            return
        bubble.configure(call_record=merged, content=summary)
        self._refreshBubbleFilter(bubble)
        self.messageListView.layoutMessages()

    @objc.python_method
    def _callDeviceId(self):
        """This device's id, read once for the life of the transcript.

        Every call bubble needs it -- it is the whole of the difference
        between "Incoming call" and "Answered on another device" -- and a
        history replay draws hundreds of them, so reading the setting per
        bubble is a cost with nothing to show for it. Cached even when it
        comes back None, which is a device id we cannot read rather than
        one we have not looked for.
        """
        if self._call_device_id is _UNSET:
            try:
                self._call_device_id = this_device_id()
            except Exception as e:
                BlinkLogger().log_debug('Cannot read this device id: %s' % e)
                self._call_device_id = None
        return self._call_device_id

    @objc.python_method
    def _bubbleFor(self, msgid):
        """The bubble drawn under this message id, or None."""
        if self.messageListView is None:
            return None
        return self.messageListView.viewForMessageId_(msgid)

    @objc.python_method
    def _locationBubble(self, msgid):
        return self._bubbleFor(msgid)

    @objc.python_method
    def _renderLocation(self, bubble):
        body = location_summary(bubble.location_latitude,
                                bubble.location_longitude,
                                accuracy=bubble.location_accuracy,
                                maps_url=bubble.location_maps_url,
                                status_text=bubble.location_status,
                                destination=bubble.location_destination)
        if body is None:
            return
        bubble.configure(content=body)
        self.messageListView.layoutMessages()

    @objc.python_method
    @run_in_gui_thread
    def updateLocationMessage(self, msgid, latitude, longitude, accuracy, destination=None,
                              timestamp=None):
        """A trail tick: extend the track, and move the pin if it is live.

        The bubble's own latitude and longitude stay the LATEST position --
        they are what the caption and the persisted row describe -- while
        which point the map pins is the slider's business. Scrubbing back
        therefore does not rewrite where the share currently is.
        """
        bubble = self._locationBubble(msgid)
        if bubble is None:
            return
        bubble.appendLocationPoint(latitude, longitude, accuracy, timestamp)
        if bubble.isTrackAtLatest():
            bubble.location_latitude = latitude
            bubble.location_longitude = longitude
            bubble.location_accuracy = accuracy
        if destination is not None:
            bubble.location_destination = destination
        self._renderLocation(bubble)
        # A share that is running changes what its summary line says, so
        # the viewport pass runs again -- it logs only when the summary
        # actually differs, which for a live share is once per tick.
        self.setNeedsMediaFetch()

    @objc.python_method
    def bubbleDidScrubLocation(self, msgid):
        """The user moved a share's slider: redraw it where they left it."""
        bubble = self._locationBubble(msgid)
        if bubble is None:
            return
        self._renderLocation(bubble)
        bubble.setNeedsDisplay_(True)

    @objc.python_method
    @run_in_gui_thread
    def setLocationMessageStatus(self, msgid, text):
        bubble = self._locationBubble(msgid)
        if bubble is None:
            return
        bubble.location_status = text
        bubble.location_ended = bool(text)
        if bubble.location_latitude is None:
            # not a location bubble after all -- keep the old behaviour
            bubble.configure(content='%s\n%s' % (bubble.content, text))
            self.messageListView.layoutMessages()
            return
        self._renderLocation(bubble)

    @objc.python_method
    @run_in_gui_thread
    def markMessage(self, msgid, state, private=False):
        if self.messageListView is None:
            return
        bubble = self.messageListView.viewForMessageId_(msgid)
        if bubble is None:
            return
        if state == 'deleted':
            self.removeMessage(msgid)
            return
        # receipts from the peer's devices come each on its own and in any order: never backwards
        # (a device that cannot show it does not undo one that did, a late delivered does not undo displayed)
        if (state == 'failed' and bubble.state in ('delivered', 'displayed')) or (state == 'delivered' and bubble.state == 'displayed'):
            return
        bubble.state = state
        if private:
            bubble.is_private = True
        bubble.setNeedsDisplay_(True)

    @objc.python_method
    def removeMessage(self, msgid):
        """Take a message out of the transcript entirely.

        The JavaScript equivalent was markDeleted(), which set the bubble to
        display:none. Removing the view outright is the native equivalent and
        also drops it from rendered_messages, so transcript search and the
        smiley toggle cannot resurrect it afterwards.
        """
        if self.messageListView is not None:
            self.messageListView.removeMessageId_(msgid)
            self._pruneOrphanDividers()
        # A ticked picture that has gone -- deleted from the other side, or
        # swept because the server no longer has its file -- must not stay
        # in the selection: Delete would then be counting a message that is
        # not on screen for anyone to see it counted.
        self._forgetSelected(msgid)
        try:
            self.rendered_messages = [m for m in self.rendered_messages if m.msgid != msgid]
        except TypeError:
            self.rendered_messages = []
        self.updateHistoryChrome()
        if self.previous_msgid == msgid:
            # the next message must not group itself onto a bubble that is gone
            self.previous_msgid = ""
            self.last_sender = None
            self._last_sender_key = _UNSET

    @objc.python_method
    @run_in_gui_thread
    def updateEncryptionLock(self, msgid, encryption=None):
        if encryption is None or self.messageListView is None:
            return
        bubble = self.messageListView.viewForMessageId_(msgid)
        if bubble is None:
            return
        bubble.encryption = encryption
        bubble.setNeedsDisplay_(True)
        # the lock takes room in the header: measure again if it came or went
        if bubble._layoutSignature() != bubble._laid_out_signature:
            self.messageListView.setNeedsMessageLayout()

    @objc.python_method
    def updateMessage(self, msgid, content, is_html, expandSmileys):
        if self.messageListView is None:
            return
        bubble = self.messageListView.viewForMessageId_(msgid)
        if bubble is None:
            return
        bubble.configure(content=content, is_html=is_html, expand_smileys=expandSmileys)

    @objc.python_method
    def toggleSmileys(self, expandSmileys):
        self.expandSmileys = expandSmileys
        if self.messageListView is None:
            return
        self.messageListView.beginUpdates()
        try:
            for entry in self.rendered_messages:
                bubble = self.messageListView.viewForMessageId_(entry.msgid)
                if bubble is not None:
                    bubble.expand_smileys = expandSmileys
                    bubble.invalidateLayout()
        finally:
            self.messageListView.endUpdates()

    # -- inline media ------------------------------------------------------

    @objc.python_method
    def _transferPeers(self):
        """(account, peer) the cache files a transfer under.

        Asked of the conversation rather than read off remote_uri: a
        Bonjour neighbour is filed under their instance id, because the
        link-local address they answer on is different every session and a
        file stored under one could never be found again.
        """
        delegate = self.delegate
        peer = None
        try:
            peer = delegate.conversation_peer_uri()
        except AttributeError:
            peer = getattr(delegate, 'remote_uri', '')
        return (str(getattr(delegate, 'local_uri', '') or 'account'),
                str(peer or 'peer'))

    @objc.python_method
    def _decryptor(self):
        """A callable that turns downloaded ciphertext into the real file.

        Handed to the cache rather than the cache reaching for keys itself:
        the cache is shared by every conversation and has no business
        holding keys.

        The key is chosen per file, from the key ids the file was actually
        sealed to -- not from whichever account this conversation is on when
        the download happens. A conversation moves between accounts on its
        own (a message arriving on another account takes it there, see
        SMSWindowManager.adoptAccount), and files that arrived on the
        account it left were then being opened with the key of the account
        it moved to: a failure indistinguishable from a corrupt download.
        The conversation's own key is still tried first and is still the
        fallback for a file whose encrypters cannot be read at all.
        """
        from MessageHost import load_private_keys
        private_key = getattr(self.delegate, 'private_key', None)
        if private_key is None and not load_private_keys():
            return None

        def decrypt(payload):
            # In the PGP worker when there is one: pgpy checks the armour of a big
            # file one bit at a time, holding the GIL for seconds (PGPFiles)
            import PGPFiles
            try:
                plaintext = PGPFiles.decrypt_file(payload)
            except Exception as e:
                BlinkLogger().log_error('Cannot decrypt a downloaded file (%d bytes): %s'
                                        % (len(payload or b''), e))
                plaintext = None
                if private_key is None:
                    return None
                # the conversation's own key may live outside the keys folder:
                # tried in Blink below, as before
            if plaintext is not None:
                return plaintext
            blob = payload
            key = private_key
            try:
                import pgpy
                from MessageHost import pgp_plaintext_bytes, private_key_for_message
                # A .asc file is ASCII armour: text that pgpy parses
                # directly. Binary OpenPGP has to be handed over as bytes
                # instead, because pgpy's armour detection decodes as UTF-8
                # and raises on the first high byte.
                try:
                    text = payload.decode('utf-8')
                except (UnicodeDecodeError, AttributeError):
                    text = None
                if text is not None and 'BEGIN PGP' in text:
                    blob = text
                message = pgpy.PGPMessage.from_blob(blob)
                key = private_key_for_message(message, private_key)
                if key is None:
                    raise ValueError('no private key on this device opens it')
                return pgp_plaintext_bytes(key.decrypt(message))
            except Exception as e:
                # The first bytes say what actually arrived: armour starts
                # '2d2d2d2d2d' ("-----"), a JPEG 'ffd8ff'. Without them a
                # decode error is unattributable.
                import binascii
                head = ''
                try:
                    head = binascii.hexlify(bytes(payload[:12])).decode()
                except Exception:
                    pass
                # Which key it was sealed to, which one was tried, and what
                # this device holds. A file encrypted to a key that is not
                # here fails exactly like a corrupt download, and the two
                # need different answers.
                try:
                    from MessageHost import (pgp_key_id, pgp_message_key_ids,
                                             load_private_keys)
                    sealed_to = ', '.join(pgp_message_key_ids(blob)) or 'unknown'
                    tried = pgp_key_id(key) or 'none'
                    held = ', '.join(sorted(load_private_keys())) or 'none'
                except Exception:
                    sealed_to = tried = held = 'unknown'
                BlinkLogger().log_error(
                    'Cannot decrypt a downloaded file (%d bytes, starts %s): %s. '
                    'Encrypted to key(s) %s; tried private key %s; this device holds %s'
                    % (len(payload or b''), head or '?', e, sealed_to, tried, held))
                return None
        return decrypt

    @objc.python_method
    def _logTransferBody(self, bubble, meta):
        """The raw envelope, when it is missing what it should carry.

        A file transfer's envelope is the message body verbatim -- no
        part of Blink rewrites it -- so a field the sender says it put
        there and that is not here was lost before this point. Printing
        the body is what tells the difference between "the sender never
        sent it" and "something between here and there trimmed it".
        """
        body = getattr(bubble, 'content', None)
        if not isinstance(body, str):
            return
        BlinkLogger().log_info('Recording %s body is %d bytes, starts %s'
                               % (meta.get('filename'), len(body),
                                  body.lstrip()[:1] or '?'))
        BlinkLogger().log_debug('Recording %s body: %s'
                                % (meta.get('filename'), body[:600]))

    @objc.python_method
    def _attachTransfer(self, bubble):
        """Record the envelope on a file-transfer bubble, and its image if
        the file already happens to be on disc."""
        _t = load_trace_tick()
        meta = transfer_envelope(getattr(bubble, 'content', None))
        load_trace_bucket('-- envelope', _t)
        if meta is None:
            return
        # Not a plain assignment: the envelope decides whether the bubble
        # carries a download row, so the geometry has to be measured again.
        # Left stale, the button was drawn against the rects of a bubble
        # that had no room for it.
        bubble.transfer_meta = meta
        # A caption set with Edit Caption, here or on another device. It
        # travels on its own message, so it is looked up rather than read
        # off the envelope.
        bubble.caption = self._mediaLabel(meta)
        # A failure this transfer already suffered in an earlier run, stored
        # in the envelope itself. Adopting it before anything touches the
        # network is the whole point: the bubble says what happened, and
        # _shouldAutoFetch declines to go and find out again.
        stored_error = meta.get('error')
        if stored_error:
            if self._isGoneReason(stored_error):
                # A file the server answered 404 for in some earlier run.
                # Nothing about it can change, so the message goes rather
                # than being replayed as a red line saying so for ever.
                FileTransferCache().note_gone(meta, str(stored_error))
                self._discardVanishedTransfer(bubble, str(stored_error))
                return
            # No transfer_status here: the caption itself already ends in a
            # warning line built from this very key (file_transfer_summary),
            # and the bubble reddens it. Setting the status too would print
            # the same sentence twice.
            FileTransferCache().note_permanent_failure(meta, str(stored_error))
        bubble.invalidateLayout()
        if self.messageListView is not None:
            # Asked for, not performed: this runs once per file transfer in
            # the page being replayed, and a synchronous pass here is a
            # full-transcript layout per transfer.
            self.messageListView.setNeedsMessageLayout()
        # The direction and the download state go in the same line as the
        # transfer itself. "It offered to download a file I had just sent"
        # is not a thing that can be diagnosed from a line that says only
        # the filename, and it has now been reported twice.
        BlinkLogger().log_debug('File transfer bubble %s: %s (%s, %s bytes) %s%s'
                                % (bubble.msgid, meta.get('filename'),
                                   self.messageCategory(bubble), meta.get('filesize'),
                                   bubble.direction,
                                   ', upload in flight' if bubble.upload_pending else ''))
        # Whether the file is already here is asked for EVERY kind, not
        # just pictures. A PDF we sent ourselves is on this disc, and the
        # bubble was offering to download it back off the server because
        # nothing had ever looked.
        _t = load_trace_tick()
        account, peer = self._transferPeers()
        path = FileTransferCache().local_file(meta, account, peer)
        load_trace_bucket('-- local file', _t)
        if path is None:
            return
        _t = load_trace_tick()
        is_image = self._rendersInline(bubble)
        load_trace_bucket('-- category', _t)
        if is_image:
            _t = load_trace_tick()
            self._noteDecrypted(bubble, path)
            if self._showMedia(bubble, path):
                load_trace_bucket('-- show media', _t)
                return
            load_trace_bucket('-- show media', _t)
        bubble.media_path = path
        _t = load_trace_tick()
        self._noteDecrypted(bubble, path)
        self._attachAudio(bubble, path)
        self._attachVideo(bubble, path)
        load_trace_bucket('-- audio/video', _t)
        bubble.invalidateLayout()
        if self.messageListView is not None:
            self.messageListView.setNeedsMessageLayout()

    @objc.python_method
    def _showMedia(self, bubble, path):
        """Render a picture into its bubble at a size that suits it.

        A tile is measured on the whole cell; a message bubble leaves room
        for the avatar column and the margins. Getting this wrong is only
        ever visible as a blurry picture -- the copy is scaled to whatever
        is asked for here and then drawn to fit whatever the layout gives
        it -- but in a grid, where the picture FILLS its cell, a copy that
        is too small is magnified rather than letterboxed.
        """
        pdf = None
        if self._isPdf(bubble):
            # Page one, when the document can be read at all. A locked or
            # broken one answers None and the bubble stays a file with its
            # icon -- which is what it was before there were previews.
            pdf = FileTransferCache().pdf_info(path)
            if pdf is None:
                BlinkLogger().log_info('No preview for %s: not a readable PDF' % path)
                bubble.media_path = path
                bubble.media_pending = False
                bubble.invalidateLayout()
                if self.messageListView is not None:
                    self.messageListView.setNeedsMessageLayout()
                return False
        width = 0.0
        try:
            if getattr(bubble, 'grid_mode', False):
                width = max(bubble.frame().size.width, 120.0)
            else:
                width = max(bubble.frame().size.width - 80.0, 120.0)
        except Exception:
            width = 320.0
        image = FileTransferCache().image(path, width * 2)   # room for Retina
        if image is None and pdf is not None:
            BlinkLogger().log_error('%s opened as a PDF but its first page did not render'
                                    % path)
            bubble.media_path = path
            bubble.media_pending = False
            bubble.invalidateLayout()
            return False
        if image is None:
            size = -1
            try:
                size = os.path.getsize(path)
            except OSError:
                pass
            BlinkLogger().log_error('%s is on disc (%d bytes) but AppKit will not '
                                    'decode it as an image' % (path, size))
            return False
        bubble.media_path = path
        bubble.media_pending = False
        bubble.pdf_pages = pdf[0] if pdf is not None else None
        natural = FileTransferCache().natural_size(path)
        bubble.media_natural_size = natural
        bubble.configure(media_image=image)
        BlinkLogger().log_info('Rendering %s at %.0fpt, source %s'
                               % (path,
                                  width,
                                  ('%dx%d' % (natural.width, natural.height))
                                  if natural is not None else 'unknown'))
        self._refreshQuotesOf(getattr(bubble, 'msgid', None))
        if self.messageListView is not None:
            self.messageListView.layoutMessages()
        return True

    @objc.python_method
    def _isPdf(self, bubble):
        return is_pdf_transfer(getattr(bubble, 'transfer_meta', None))

    @objc.python_method
    def _rendersInline(self, bubble):
        """Whether the file, once here, is drawn as the bubble's picture.

        A photograph, or page one of a PDF. A movie gets its picture from
        the poster generator instead, and everything else keeps its icon.
        """
        return self.messageCategory(bubble) == 'image' or self._isPdf(bubble)

    @objc.python_method
    def _autoFetchLimit(self, bubble):
        """How big this file may be and still fetch itself, or None.

        None means "not automatically, whatever the size" -- a document, a
        recording, or a video old enough that nobody is still catching up
        on it. Returning the LIMIT rather than a yes/no is what lets the
        log say which cap a file failed, instead of "click to download".
        """
        category = self.messageCategory(bubble)
        if category == 'image':
            return MAX_AUTO_IMAGE_BYTES
        if self._isPdf(bubble):
            return MAX_AUTO_PDF_BYTES
        if category == 'video':
            # Recent only. A picture is cheap enough to fetch whenever it
            # scrolls past, but a scroll back through a year of clips would
            # quietly pull down gigabytes, so a video earns its automatic
            # fetch by still being current.
            age = self._ageInDays(bubble)
            if age is None or age > AUTO_VIDEO_MAX_AGE_DAYS:
                return None
            return MAX_AUTO_VIDEO_BYTES
        return None

    @objc.python_method
    def _ageInDays(self, bubble):
        """How old this message is, in days, or None if it cannot be told.

        None rather than 0 for an unreadable timestamp: not knowing the age
        must fail the recency test rather than pass it, or a row with a
        broken stamp becomes the one video that always downloads itself.
        """
        stamp = self._epoch(getattr(bubble, 'message_timestamp', None))
        if stamp is None:
            return None
        return max(time.time() - stamp, 0.0) / 86400.0

    @objc.python_method
    def _shouldAutoFetch(self, bubble):
        meta = getattr(bubble, 'transfer_meta', None)
        if meta is None or bubble.media_image is not None or bubble.media_pending:
            return False
        limit = self._autoFetchLimit(bubble)
        if limit is None:
            return False               # not a kind that fetches itself
        try:
            if int(meta.get('filesize') or 0) > limit:
                return False           # big enough to be the user's decision
        except (TypeError, ValueError):
            pass
        if is_encrypted(meta) and self._decryptor() is None:
            return False               # nothing useful to do with the bytes yet
        if FileTransferCache().failure(meta) is not None:
            return False
        return True

    @objc.python_method
    def startTransferProgressTimer(self):
        """Poll the transfers in flight while there are any.

        NSURLSession reports nothing through a completion handler, so the
        bar is driven by asking each task's NSProgress where it has got to.
        The timer exists only while something is downloading -- an idle
        conversation does no work.
        """
        if self._progress_timer is not None:
            return
        self._progress_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.2, self, "transferProgressTimer:", None, True)

    def transferProgressTimer_(self, timer):
        if self.messageListView is None:
            self.stopTransferProgressTimer()
            return
        cache = FileTransferCache()
        active = 0
        for view in self.messageListView.subviews():
            incoming = getattr(view, 'media_pending', False)
            outgoing = getattr(view, 'upload_pending', False)
            if not incoming and not outgoing:
                continue
            meta = getattr(view, 'transfer_meta', None)
            if meta is None:
                continue
            if getattr(view, 'transfer_pushed', False):
                # Somebody is reporting this one's progress directly. The
                # cache only knows about NSURLSession transfers, so asking
                # it about an MSRP session returns nothing and would erase
                # the figure that was just pushed in.
                continue
            active += 1
            progress = cache.upload_progress(meta) if outgoing else cache.progress(meta)
            if progress != view.transfer_progress:
                view.transfer_progress = progress
                view.setNeedsDisplay_(True)
        if not active:
            self.stopTransferProgressTimer()

    @objc.python_method
    def stopTransferProgressTimer(self):
        if self._progress_timer is not None:
            try:
                self._progress_timer.invalidate()
            except Exception:
                pass
            self._progress_timer = None

    @objc.python_method
    def _setTransferStatus(self, bubble, text, failed=False):
        bubble.transfer_status = text
        bubble.transfer_failed = bool(text) and bool(failed)
        bubble.invalidateLayout()
        if self.messageListView is not None:
            self.messageListView.layoutMessages()

    @objc.python_method
    def _deliverTransfer(self, bubble, path, open_when_ready, save_when_ready=False):
        """A file has arrived: show it, or hand it to the system.

        A picture becomes the bubble. Anything else Blink cannot render --
        a PDF, an archive, a recording -- is opened with whatever the user
        normally opens that kind of file with, which is the only sensible
        thing a chat client can do with it.
        """
        bubble.media_pending = False
        bubble.transfer_progress = None
        if path is None:
            # Say WHY. "Download failed, click to retry" sends the user back
            # to click a button that is going to fail exactly the same way --
            # a file the server no longer holds is not a transient error, and
            # neither is a body we have no key for. The reason is already in
            # the log; the bubble is where the user is looking.
            reason = None
            meta = getattr(bubble, 'transfer_meta', None)
            if meta is not None:
                try:
                    reason = FileTransferCache().failure(meta)
                except Exception:
                    reason = None
            if reason:
                text = NSLocalizedString("Download failed: %s" % reason, "Label")
            else:
                text = NSLocalizedString("Download failed, click to retry", "Label")
            if meta is not None and FileTransferCache().is_gone(meta):
                # Not shown as a failure at all. There is nothing for the
                # user to do about a file the server no longer has, and a
                # grid of red "download failed" cells is a wall of dead
                # ends where there should be pictures.
                self._discardVanishedTransfer(bubble, reason)
                return
            self._setTransferStatus(bubble, text, failed=True)
            if reason and meta is not None \
                    and FileTransferCache().is_permanent_failure(meta):
                self._rememberTransferFailure(bubble, reason)
            return

        bubble.media_path = path
        self._noteDecrypted(bubble, path)
        # An earlier verdict this download just disproved -- a restored key,
        # a file the server put back, a bug we fixed.
        self._forgetTransferFailure(bubble)
        self._attachAudio(bubble, path)
        self._attachVideo(bubble, path)
        if self._rendersInline(bubble):
            self._setTransferStatus(bubble, None)
            self._showMedia(bubble, path)
            if save_when_ready:
                self._saveFileAs(bubble, path)
            return

        self._setTransferStatus(bubble, None)
        if save_when_ready:
            self._saveFileAs(bubble, path)
            return
        if open_when_ready and (getattr(bubble, 'audio_path', None)
                                or getattr(bubble, 'video_path', None)):
            # Download on a recording or a movie means "make it playable
            # here", not "hand it to whatever owns .m4a". The player is
            # the point.
            self.bubbleDidRequestPlayPause(bubble.msgid)
            return
        if open_when_ready:
            BlinkLogger().log_info('Opening %s' % path)
            try:
                NSWorkspace.sharedWorkspace().openFile_(path)
            except Exception as e:
                BlinkLogger().log_error('Cannot open %s: %s' % (path, e))

    # What the server says when the file is not there. Matched on the
    # reason TEXT as well as on the live verdict, because a failure
    # recorded in an earlier run comes back as the sentence that was
    # written into the message's envelope and nothing else.
    GONE_MARKERS = ('HTTP 404', 'HTTP 410')

    @objc.python_method
    def _isGoneReason(self, reason):
        reason = str(reason or '')
        return any(marker in reason for marker in self.GONE_MARKERS)

    @objc.python_method
    def _discardVanishedTransfer(self, bubble, reason):
        """Forget a message whose file the server no longer has.

        Hidden at once, removed and deleted from history a moment later.
        The two are separate on purpose: this is reached from inside the
        render loop, which goes on to use the bubble it has just inserted,
        and taking a view out of the list underneath it is how a page ends
        up laid out around a hole. So the sweep is coalesced onto a timer
        and does the removal once, for everything that turned out to be
        gone in the same pass.

        The row goes with it, LOCALLY: delete_message(local=True) does not
        send the removal to the other side. Their copy of the message is
        theirs, and a file that expired off the server is not a reason to
        reach into someone else's transcript.
        """
        msgid = getattr(bubble, 'msgid', None)
        if not msgid:
            return
        meta = getattr(bubble, 'transfer_meta', None) or {}
        try:
            account, peer = self._transferPeers()
            if meta and FileTransferCache().local_file(meta, account, peer):
                # The file is on this disc. What the server says about it is
                # then only about the server: the picture draws from here,
                # and a message we can still show is not one to throw away.
                return
        except Exception:
            pass
        try:
            if not bubble.isHidden():
                bubble.setHidden_(True)
        except Exception:
            pass
        if self._vanished_transfers is None:
            self._vanished_transfers = {}
        self._vanished_transfers[str(msgid)] = (meta.get('filename') or str(msgid),
                                                str(reason or ''))
        if self._vanished_sweep_pending:
            return
        self._vanished_sweep_pending = True
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.25, self, "vanishedSweepTimer:", None, False)

    def vanishedSweepTimer_(self, timer):
        self._vanished_sweep_pending = False
        vanished, self._vanished_transfers = self._vanished_transfers or {}, {}
        if not vanished:
            return
        delete = getattr(self.delegate, 'delete_message', None)
        for msgid, (name, reason) in vanished.items():
            BlinkLogger().log_info('Dropping %s: %s' % (name, reason))
            if delete is None:
                # No delegate to delete through -- the history viewer, say.
                # The bubble still goes; the row is not ours to remove.
                self.removeMessage(msgid)
                continue
            try:
                # local=True: delete our copy, tell nobody.
                delete(msgid, local=True)
            except Exception as e:
                BlinkLogger().log_error('Cannot drop %s: %s' % (msgid, e))
                self.removeMessage(msgid)
        BlinkLogger().log_info('Dropped %d message(s) whose file the server no longer has'
                               % len(vanished))
        if self.messageListView is not None:
            self.messageListView.layoutMessages()
        self.setNeedsFilterRebuild()
        self.setNeedsHistoryChrome()

    @objc.python_method
    def _rememberTransferFailure(self, bubble, reason):
        """Write a permanent failure into the message's own envelope.

        The in-memory memo dies with the process, so before this a dead
        transfer looked perfectly fetchable again after a relaunch: the
        user clicked Download, waited for the round trip, and was told what
        we already knew last session. The envelope in chat_messages is
        where the bubble is built from, and file_transfer_summary already
        renders an `error` key as its own line, so the reason replays for
        free -- no schema change, no second lookup by transfer id.

        Only permanent failures are written. A timeout says nothing about
        the file, and remembering one would turn a moment of bad network
        into a transfer that never fetches again.
        """
        msgid = getattr(bubble, 'msgid', None)
        if not msgid:
            return
        history = getattr(self.delegate, 'history', None)
        if history is None:
            return
        try:
            # update_message_body is @run_in_db_thread, and the merge runs
            # inside it: the row's envelope is the authority on every field
            # but this one.
            history.update_message_body(msgid, transfer_error_note(reason),
                                        merge=merge_transfer_error)
        except Exception as e:
            BlinkLogger().log_error('Cannot record the failure of %s: %s' % (msgid, e))

    @objc.python_method
    def _forgetTransferFailure(self, bubble):
        """Clear a stored failure that a later attempt disproved."""
        msgid = getattr(bubble, 'msgid', None)
        if not msgid:
            return
        meta = getattr(bubble, 'transfer_meta', None)
        if not isinstance(meta, dict) or not meta.get('error'):
            return                      # nothing was ever written
        meta.pop('error', None)
        # The caption is built from the bubble's copy of the envelope, not
        # from meta, so the warning line would otherwise stay on screen
        # until the conversation was reloaded.
        try:
            cleaned = merge_transfer_error(getattr(bubble, 'content', None),
                                           transfer_error_note(None))
            if cleaned is not None and cleaned != getattr(bubble, 'content', None):
                bubble.configure(content=cleaned)
        except Exception:
            pass
        history = getattr(self.delegate, 'history', None)
        if history is None:
            return
        try:
            history.update_message_body(msgid, transfer_error_note(None),
                                        merge=merge_transfer_error)
        except Exception as e:
            BlinkLogger().log_error('Cannot clear the failure of %s: %s' % (msgid, e))

    @objc.python_method
    def fetchMediaForBubble(self, bubble, force=False, open_when_ready=False,
                            save_when_ready=False):
        meta = getattr(bubble, 'transfer_meta', None)
        if meta is None:
            return False
        if bubble.media_image is not None or bubble.media_pending:
            return False
        if not force and not self._shouldAutoFetch(bubble):
            return False

        account, peer = self._transferPeers()
        bubble.media_pending = True
        bubble._media_status_logged = None      # force the next status line
        BlinkLogger().log_info('Fetching %s for %s'
                               % (meta.get('filename'), peer))
        # The bar itself is the status now; the caption stays as it was.
        bubble.transfer_progress = (0.0, 'download')
        self._setTransferStatus(bubble, None)
        self.startTransferProgressTimer()

        def arrived(path):
            self._deliverTransfer(bubble, path, open_when_ready, save_when_ready)

        path = FileTransferCache().fetch(meta, account, peer, arrived,
                                         decrypt=self._decryptor(), force=force)
        if path is not None:
            self._deliverTransfer(bubble, path, open_when_ready, save_when_ready)
        return True

    @objc.python_method
    def bubbleDidRequestDownload(self, msgid):
        """Fetch and decrypt a file, and stop there.

        Download brings the file here, nothing more: a picture becomes the
        bubble, anything else simply becomes available. Opening it is a
        click on the bubble, and keeping it is the save affordance -- both
        deliberate acts, neither of which should be done on the user's
        behalf just because they asked for the bytes.

        Whatever the automatic rules say: they exist to keep scrolling from
        pulling down the world, not to argue with someone who has just asked
        for a particular file.
        """
        if self.messageListView is None:
            return False
        bubble = self.messageListView.viewForMessageId_(msgid)
        if bubble is None or getattr(bubble, 'transfer_meta', None) is None:
            return False
        return self.fetchMediaForBubble(bubble, force=True)

    @objc.python_method
    @run_in_gui_thread
    def attachLocalMedia(self, msgid, path):
        """Show an outgoing transfer from the file the user picked.

        The remote copy does not exist yet, and waiting for a round trip
        before showing anything would make sending a photograph feel
        broken on a slow link. The bubble renders the local original and
        the bar reports the upload over it.
        """
        bubble = self.messageListView.viewForMessageId_(msgid) \
            if self.messageListView is not None else None
        if bubble is None:
            return
        bubble.upload_pending = True
        bubble.transfer_progress = (0.0, 'upload')
        if self._rendersInline(bubble) and os.path.exists(path):
            self._showMedia(bubble, path)
        else:
            bubble.invalidateLayout()
            self.messageListView.layoutMessages()
        self.startTransferProgressTimer()

    @objc.python_method
    @run_in_gui_thread
    def setTransferProgress(self, msgid, fraction, phase='upload'):
        """Report a transfer's progress from outside.

        For a transfer this application is not driving through
        NSURLSession -- an MSRP session, which reports its own progress by
        notification. The polling timer cannot ask the cache about one, so
        the figure is pushed here instead and the bubble is marked so the
        timer leaves it alone.
        """
        bubble = self.messageListView.viewForMessageId_(msgid) \
            if self.messageListView is not None else None
        if bubble is None:
            return
        bubble.upload_pending = True
        bubble.transfer_pushed = True
        bubble.transfer_progress = (max(0.0, min(1.0, float(fraction))), phase)
        bubble.setNeedsDisplay_(True)

    @objc.python_method
    @run_in_gui_thread
    def clearTransferProgress(self, msgid):
        bubble = self.messageListView.viewForMessageId_(msgid) \
            if self.messageListView is not None else None
        if bubble is None:
            return
        bubble.upload_pending = False
        bubble.transfer_pushed = False
        bubble.transfer_progress = None
        bubble.invalidateLayout()
        self.messageListView.layoutMessages()

    @objc.python_method
    def applyTranscriptFontSize(self, size):
        """Redraw every bubble at a new body size.

        Each bubble keeps its own size rather than reading the global one at
        draw time, so that a conversation opened later cannot silently
        disagree with one already on screen. Changing it is therefore a
        walk over the views, and a relayout: the text is a different height
        now, so the bubbles around it have to move. The composer moves with
        them -- it is the same reader's eyes.
        """
        self.applyComposerFontSize(size)
        if self.messageListView is None:
            return
        for view in list(self.messageListView.subviews()):
            if not hasattr(view, 'font_size'):
                continue
            if abs(float(view.font_size) - float(size)) < 0.01:
                continue
            view.font_size = size
            view.invalidateLayout()
        self.messageListView.layoutMessages()

    @objc.python_method
    def bubbleDidRequestSaveAs(self, msgid):
        """Put a copy of the file wherever the user wants to keep it.

        Downloading and saving are two different things. Download brings a
        file into Blink's own store so the bubble can show it; this hands a
        decrypted copy to the user's filesystem -- fetching it first if it
        is not here yet, so a file never has to be downloaded twice.
        """
        if self.messageListView is None:
            return False
        bubble = self.messageListView.viewForMessageId_(msgid)
        if bubble is None or getattr(bubble, 'transfer_meta', None) is None:
            return False
        path = getattr(bubble, 'media_path', None)
        if path and os.path.exists(path):
            self._saveFileAs(bubble, path)
            return True
        if bubble.media_pending:
            return True                # already on its way; it will save itself
        return self.fetchMediaForBubble(bubble, force=True, save_when_ready=True)

    @objc.python_method
    def _saveFileAs(self, bubble, path):
        from AppKit import NSSavePanel, NSFileHandlingPanelOKButton
        from FileTransferCache import display_name
        meta = getattr(bubble, 'transfer_meta', None) or {}
        name = display_name(meta) or os.path.basename(path)
        panel = NSSavePanel.savePanel()
        panel.setTitle_(NSLocalizedString("Save File As", "Window title"))
        panel.setNameFieldStringValue_(str(name))
        panel.setCanCreateDirectories_(True)
        if panel.runModal() != NSFileHandlingPanelOKButton:
            return
        try:
            target = panel.URL().path()
        except Exception:
            return
        try:
            shutil.copyfile(path, target)
            BlinkLogger().log_info('Saved %s as %s' % (name, target))
        except Exception as e:
            BlinkLogger().log_error('Cannot save %s as %s: %s' % (path, target, e))

    @objc.python_method
    def _mediaStatus(self, bubble):
        """One line describing where a file bubble stands, for the log.

        Every reason a picture can fail to appear is invisible from the
        outside -- wrong category, over the size cap, no key, a dead URL, a
        file on disc that will not decode -- so each one says so by name.
        """
        meta = getattr(bubble, 'transfer_meta', None)
        if meta is None:
            return 'not a file transfer'

        from FileTransferCache import display_name
        name = display_name(meta)
        size = meta.get('filesize')
        category = self.messageCategory(bubble)
        cache = FileTransferCache()
        account, peer = self._transferPeers()
        detail = '%s (%s, %s bytes)' % (name, category, size)

        if bubble.media_image is not None:
            return '%s: rendered from %s' % (detail, bubble.media_path)
        if bubble.media_pending:
            return '%s: downloading' % detail

        failure = cache.failure(meta)
        if failure is not None:
            return '%s: failed -- %s' % (detail, failure)

        path = cache.local_file(meta, account, peer)
        if path is not None:
            if self._isPdf(bubble):
                return '%s: PDF here at %s, no preview' % (detail, path)
            if category != 'image':
                return '%s: here, at %s' % (detail, path)
            return '%s: on disc at %s but not decoded as an image' % (detail, path)

        limit = self._autoFetchLimit(bubble)
        if limit is None:
            if category == 'video':
                # The one automatic fetch that can be refused on age, so
                # say the age rather than leaving "click to download" to
                # stand for two different reasons.
                age = self._ageInDays(bubble)
                return ('%s: %s, click to download'
                        % (detail, ('%.0f days old, past the %d day automatic limit'
                                    % (age, AUTO_VIDEO_MAX_AGE_DAYS)) if age is not None
                           else 'no readable timestamp'))
            return '%s: not fetched automatically, click to download' % detail
        try:
            if int(size or 0) > limit:
                return ('%s: larger than the %d byte automatic limit, click to download'
                        % (detail, limit))
        except (TypeError, ValueError):
            pass
        if is_encrypted(meta) and self._decryptor() is None:
            return '%s: encrypted and no private key is loaded yet' % detail
        return '%s: queued for download' % detail

    @objc.python_method
    def fetchVisibleMedia(self):
        """Fetch the pictures the user can actually see.

        Scrolling through years of history should not pull down every file
        ever sent, and anything on screen is by definition something the
        user is looking at.
        """
        if self.messageListView is None:
            return
        try:
            scrollview = self.outputView
            visible = scrollview.documentVisibleRect()
            seen = 0
            for view in self.messageListView.subviews():
                if getattr(view, 'transfer_meta', None) is None:
                    continue
                if view.isHidden():
                    # Filtered out, and its frame is whatever it was before
                    # it was hidden -- not something to measure against the
                    # viewport.
                    continue
                if not NSIntersectsRect(visible, view.frame()):
                    continue
                seen += 1
                status = self._mediaStatus(view)
                # Only when it changes: this runs on every scroll, and a
                # status repeated per frame would bury everything else.
                if getattr(view, '_media_status_logged', None) != status:
                    view._media_status_logged = status
                    BlinkLogger().log_debug('Media in view -- %s' % status)
                self.fetchMediaForBubble(view)
            if seen:
                BlinkLogger().log_debug('%d file transfer(s) in the viewport' % seen)
        except Exception as e:
            BlinkLogger().log_error('Cannot fetch visible media: %s' % e)

    @objc.python_method
    def fetchVisibleTrails(self):
        """Load a map's trail when the map is on screen, and not before.

        Trail ticks are excluded from the page fetch: a share that ran for an
        hour holds hundreds of them, and the share's own row already carries
        the trail Blink accumulated while it was running. What is left is the
        older case -- a share recorded before that was persisted, whose bubble
        arrives with a single point. Those are read here, once, and only for a
        map the user is actually looking at.
        """
        if self.messageListView is None:
            return
        loader = getattr(self.delegate, 'loadTrailForBubble', None)
        if loader is None:
            return
        try:
            visible = self.outputView.documentVisibleRect()
            for view in self.messageListView.subviews():
                if getattr(view, 'kind', None) != MessageBubbleView.KIND_LOCATION:
                    continue
                if view.isHidden() or view.__dict__.get('_trail_requested'):
                    continue
                if len(view.location_track or []) > 1:
                    continue            # the origin row brought its trail
                if not NSIntersectsRect(visible, view.frame()):
                    continue
                view._trail_requested = True
                loader(view.msgid)
        except Exception as e:
            BlinkLogger().log_error('Cannot load visible trails: %s' % e)

    @objc.python_method
    def logVisibleLocationSessions(self):
        """One line per location share the user is actually looking at.

        A share is the one message type that keeps changing after it
        arrives, and until now the only trace of that was the pin moving.
        This says what the share amounts to -- how long it ran, how many
        ticks it took, how far it went -- and it says it once per state
        rather than once per scroll, so scrolling past a conversation full
        of shares does not flood the log.
        """
        if self.messageListView is None:
            return
        try:
            visible = self.outputView.documentVisibleRect()
        except Exception:
            return

        for view in self.messageListView.subviews():
            if getattr(view, 'kind', None) != MessageBubbleView.KIND_LOCATION:
                continue
            if view.isHidden():
                continue
            try:
                if not NSIntersectsRect(visible, view.frame()):
                    continue
            except Exception:
                continue
            summary = self._locationSessionSummary(view)
            if getattr(view, '_location_logged', None) == summary:
                continue
            view._location_logged = summary
            BlinkLogger().log_info('Location in view -- %s' % summary)

    @objc.python_method
    def _locationSessionSummary(self, bubble):
        """What a share looks like from the outside: ticks, span, distance."""
        track = list(getattr(bubble, 'location_track', None) or [])
        parts = ['session=%s' % bubble.msgid,
                 'ticks=%d' % len(track)]

        stamps = [_epoch_seconds(point.get('timestamp')) for point in track]
        stamps = [value for value in stamps if value is not None]
        if len(stamps) > 1:
            parts.append('duration=%s' % _duration_label(max(stamps) - min(stamps)))
        elif track:
            parts.append('duration=-')

        distance = 0.0
        for first, second in zip(track, track[1:]):
            distance += _haversine(first['latitude'], first['longitude'],
                                   second['latitude'], second['longitude'])
        if distance:
            parts.append('distance=%s' % ('%.0f m' % distance if distance < 1000
                                          else '%.2f km' % (distance / 1000.0)))

        accuracies = [point.get('accuracy') for point in track
                      if point.get('accuracy') is not None]
        if accuracies:
            parts.append('accuracy=%d-%d m' % (int(min(accuracies)), int(max(accuracies))))

        last = track[-1] if track else None
        if last is not None:
            parts.append('last=%.5f,%.5f' % (last['latitude'], last['longitude']))
        parts.append('showing=%d' % (bubble.trackIndex() + 1) if track else 'showing=-')
        parts.append('state=%s' % ('ended' if getattr(bubble, 'location_ended', False)
                                   else 'live'))
        if getattr(bubble, 'location_destination', None):
            parts.append('has_destination')
        return ' '.join(parts)

    @objc.python_method
    def setNeedsMediaFetch(self):
        if self._media_fetch_pending:
            return
        self._media_fetch_pending = True
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.3, self, "mediaFetchTimer:", None, False)

    def mediaFetchTimer_(self, timer):
        self._media_fetch_pending = False
        self.fetchVisibleMedia()
        self.fetchVisibleTrails()
        self.logVisibleLocationSessions()

    # -- content-type filter -----------------------------------------------

    @objc.python_method
    @run_in_gui_thread
    def setNeedsHistoryChrome(self):
        """Coalesce the loaded-range label: it reads every bubble.

        On the GUI thread, whoever asks, for the same reason as
        setNeedsFilterRebuild: the timer attaches to the run loop of the
        thread that schedules it, and replay_history asks for this from the
        history thread once the page has been handed over. That armed a
        timer which could never fire and left the pending flag set, so every
        later request -- from the GUI thread or not -- was dropped as
        already pending, and the range label and the search box stayed
        exactly as the conversation opened them: hidden.

        loadedMessageRange() walks the whole transcript to say what is on
        screen, and _insert called it once per message -- O(n^2) over a
        replayed page for a label that only has to be right once the page is
        there. The delay is not perceptible; the label is chrome, not content.
        """
        if self._history_chrome_pending:
            return
        self._history_chrome_pending = True
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.1, self, "historyChromeTimer:", None, False)

    def historyChromeTimer_(self, timer):
        self._history_chrome_pending = False
        self.updateHistoryChrome()

    @objc.python_method
    @run_in_gui_thread
    def setNeedsFilterRebuild(self):
        """Coalesce chip rebuilds: history replay inserts thousands of
        messages one at a time and each could change what types exist.

        On the GUI thread, whoever asks. The timer that does the rebuild
        attaches to the run loop of the thread that schedules it, so one
        call from the history thread armed a timer that could never fire
        and left the pending flag set -- and every later request, from the
        GUI thread or not, was then dropped as already pending. The filter
        bar stayed exactly as it was at that moment, which for a
        conversation still loading its first page meant hidden.
        """
        if self._filter_rebuild_pending:
            return
        self._filter_rebuild_pending = True
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.25, self, "filterRebuildTimer:", None, False)

    def filterRebuildTimer_(self, timer):
        self._filter_rebuild_pending = False
        self.rebuildMessageFilter()

    @objc.python_method
    def messageCategory(self, bubble):
        """Which filter chip a bubble belongs to, or None for chrome.

        Mirrors Sylk Mobile's classification so the same message lands under
        the same chip on both: a file transfer by its envelope, a location by
        its kind, everything else as text.
        """
        kind = getattr(bubble, 'kind', None)
        if kind in (MessageBubbleView.KIND_DATE, MessageBubbleView.KIND_SYSTEM):
            return None
        if kind == MessageBubbleView.KIND_LOCATION:
            return 'location'
        if kind == MessageBubbleView.KIND_CALL:
            # Its own chip, the same word classify_category stores for the
            # row, so the Calls page read from SQL and the bubbles it draws
            # agree about what belongs on it.
            return 'call'
        category = file_transfer_category(getattr(bubble, 'content', None))
        if category is not None:
            return category
        return 'text'

    @objc.python_method
    def _logGridGeometry(self):
        """The first tile's numbers, so a wrong-looking grid can be read.

        Cell size, the rect the picture is drawn into and the size of the
        copy being drawn: between them they say whether a tile is small
        because the cell is small, or magnified because the copy is.
        """
        try:
            index = 0
            total = self.messageListView.frame()
            BlinkLogger().log_debug('Grid: list is %.0fx%.0f in a viewport %.0f wide'
                                   % (total.size.width, total.size.height,
                                      self.outputView.contentSize().width))
            for view in self.messageListView.subviews():
                if view.isHidden() or not getattr(view, 'grid_mode', False):
                    continue
                frame = view.frame()
                rect = getattr(view, '_map_rect', None)
                image = getattr(view, 'media_image', None)
                size = image.size() if image is not None else None
                BlinkLogger().log_debug(
                    'Grid tile %d at %.0f,%.0f size %.0fx%.0f; picture into '
                    '%.0f,%.0f %.0fx%.0f; copy %s'
                    % (index, frame.origin.x, frame.origin.y,
                       frame.size.width, frame.size.height,
                       rect.origin.x if rect else 0, rect.origin.y if rect else 0,
                       rect.size.width if rect else 0, rect.size.height if rect else 0,
                       ('%.0fx%.0f' % (size.width, size.height)) if size else 'none'))
                index += 1
                if index >= 6:
                    return
        except Exception as e:
            BlinkLogger().log_debug('Cannot describe the grid: %s' % e)

    @objc.python_method
    def _refreshBubbleFilter(self, bubble):
        """Test one bubble against the filter again, after its kind changed.

        A location bubble is born as a TEXT bubble: showMessage builds it
        and inserts it, and showLocationMessage switches it to
        KIND_LOCATION only afterwards, because everything a map inherits
        -- grouping, avatar, ticks, header -- comes from the text path.
        _insert had already asked whether the bubble belonged in the
        current filter, and at that moment the honest answer was "this is
        text". So under the Locations filter every map hid itself the
        instant it was drawn, and the grid came up empty in a conversation
        full of shares.

        A call is born the same way: showCallMessage switches it to
        KIND_CALL after the insert, so under the Calls filter it would hide
        itself for the same reason. Nothing else in the transcript changes
        category after insertion -- a file transfer is classified from its
        envelope, which the bubble carries before it is inserted.
        """
        if bubble is None or self.messageListView is None:
            return
        hidden = not self.bubbleMatchesFilter(bubble, self.message_filter)
        if bool(bubble.isHidden()) == hidden:
            return
        bubble.setHidden_(hidden)
        BlinkLogger().log_debug('Bubble %s %s by the %s filter once it became a %s'
                                % (bubble.msgid, 'hidden' if hidden else 'shown',
                                   self.message_filter or 'all', bubble.kind))
        self.messageListView.setNeedsMessageLayout()
        self.setNeedsDividerSweep()

    @objc.python_method
    def bubbleMatchesFilter(self, bubble, category):
        if category is None:
            return True
        own = self.messageCategory(bubble)
        if own is None:
            # Dividers and system notes have no type of their own. While a
            # filter is on they would head sections that are no longer
            # there, so they go with it.
            return False
        if category == 'links':
            # A subset of text, exactly as mobile treats it.
            return own == 'text' and bool(_url_re.search(str(bubble.content or '')))
        return own == category

    @objc.python_method
    def presentCategories(self):
        """The categories this conversation actually holds, in chip order.

        Empty chips are dropped, like mobile -- a bar full of types the
        contact has never sent says nothing.

        Asked of the conversation rather than of the page whenever the
        delegate can answer it. A page is one category deep now: counted off
        the bubbles on screen, choosing Images would leave a bar with Images
        as its only chip and no way back to the conversation.
        """
        stored = getattr(self.delegate, 'available_categories', None)
        if stored:
            return [(key, title) for key, title in MESSAGE_CATEGORIES if key in stored]

        present = set()
        has_link = False
        if self.messageListView is not None:
            for view in self.messageListView.subviews():
                category = self.messageCategory(view)
                if category is None:
                    continue
                present.add(category)
                if category == 'text' and not has_link:
                    has_link = bool(_url_re.search(str(view.content or '')))
        if has_link:
            present.add('links')
        found = [(key, title) for key, title in MESSAGE_CATEGORIES if key in present]
        BlinkLogger().log_debug('Filter categories present: %s'
                                % (', '.join(key for key, _ in found) or 'none'))
        return found

    @objc.python_method
    @run_in_gui_thread
    def rebuildMessageFilter(self):
        control = self.messageFilterControl
        if control is None:
            # Not every transcript has a filter bar -- the history viewer's
            # nib deliberately leaves it out -- so this is a configuration,
            # not a fault.
            BlinkLogger().log_debug('No message filter control is connected; '
                                    'no filtering is offered')
            return

        # Wired here rather than trusting the nib: the connection is
        # hand-authored XML, and a target that silently fails to bind looks
        # exactly like a filter that does nothing.
        control.setTarget_(self)
        control.setAction_('filterMessages:')

        categories = self.presentCategories()
        # A conference room's chat gets no filter bar at all.
        session = getattr(self.delegate, 'sessionController', None)
        if session is not None and getattr(session, 'remote_focus', False):
            BlinkLogger().log_debug('Filter bar hidden: conference chat')
            categories = []
        # One type on its own is not a choice; the bar only earns its row
        # when there is something to switch between.
        if len(categories) < 2:
            # Two different reasons to end up here, and only one of them is
            # worth a line in the log. awakeFromNib builds the bar before
            # the first page has been fetched, so the conversation has not
            # said what it holds and the list is empty: that is the bar
            # waiting, not a conversation with one kind of message in it,
            # and reporting "only 0 category present" for every conversation
            # the user opens says nothing except that the transcript has not
            # loaded yet. The real rebuild follows from
            # _noteAvailableCategories once the page is in.
            known = getattr(self.delegate, 'available_categories', None)
            drawn = (self.messageListView is not None
                     and len(self.messageListView.subviews()) > 0)
            # Debug either way: a conversation holding one kind of message
            # is the ordinary case, not an event, and this runs on every
            # rebuild -- which is every page of history that lands.
            if known or drawn:
                BlinkLogger().log_debug('Filter bar hidden: only %d category present'
                                        % len(categories))
            else:
                BlinkLogger().log_debug('Filter bar hidden: the conversation has '
                                        'not said what it holds yet')
            control.setHidden_(True)
            self._layoutHistoryChrome()
            self._layoutFilterRow(False)
            if self.message_filter is not None:
                self.message_filter = None
                self.applyMessageFilter()
            return

        titles = [NSLocalizedString("All", "Label")] + [title for _, title in categories]
        self._filter_keys = [None] + [key for key, _ in categories]
        control.setHidden_(False)
        control.setSegmentCount_(len(titles))
        for index, title in enumerate(titles):
            control.setLabel_forSegment_(title, index)
            control.setWidth_forSegment_(0, index)      # 0 = fit the label
        try:
            selected = list(self._filter_keys).index(self.message_filter)
        except ValueError:
            selected = 0
            self.message_filter = None
        control.setSelectedSegment_(selected)
        self._installGridColumnsControl()
        self._installDownloadAllButton()
        self._layoutHistoryChrome()
        self._layoutFilterRow(self.message_filter in GRID_CATEGORIES)
        BlinkLogger().log_debug('Filter bar: %s (selected %s)'
                                % (' | '.join(titles), titles[selected]))

    # -- how wide the grid is ----------------------------------------------

    @objc.python_method
    def _installGridColumnsControl(self):
        """The tile-count picker, beside the filter chips.

        Built here rather than in the nib because the nib is hand-authored
        XML shared by three viewers, and a control added to it has to be
        added three times and connected by hand each time. It only shows
        while the transcript is a grid: there is nothing for it to say
        about a column of messages.
        """
        if self._columns_control is not None:
            return
        control = self.messageFilterControl
        parent = control.superview() if control is not None else None
        if parent is None:
            return
        try:
            popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(
                NSMakeRect(0, 0, 96, 20), False)
            try:
                from AppKit import NSControlSizeSmall
            except ImportError:
                NSControlSizeSmall = 1
            popup.cell().setControlSize_(NSControlSizeSmall)
            popup.setFont_(NSFont.systemFontOfSize_(NSFont.smallSystemFontSize()))
            popup.setAutoresizingMask_(NSViewMinXMargin | NSViewMinYMargin)
            popup.setToolTip_(NSLocalizedString("How many pictures the grid puts across", "Tooltip"))
            for columns in GRID_COLUMN_CHOICES:
                popup.addItemWithTitle_(NSLocalizedString("%d columns", "Label") % columns)
                # The number itself, not the title: the title is translated
                # and parsing it back is how a localised build ends up with
                # a one-column grid.
                popup.lastItem().setRepresentedObject_(columns)
            popup.setTarget_(self)
            popup.setAction_('gridColumnsChanged:')
            popup.sizeToFit()
            popup.setHidden_(True)
            parent.addSubview_(popup)
            self._columns_control = popup
            self._selectGridColumns(preferred_grid_columns())
            BlinkLogger().log_debug('Grid width picker installed, showing %d columns'
                                    % preferred_grid_columns())
        except Exception as e:
            BlinkLogger().log_error('Cannot build the grid width picker: %s' % e)

    @objc.python_method
    def _selectGridColumns(self, columns):
        popup = self._columns_control
        if popup is None:
            return
        try:
            index = list(GRID_COLUMN_CHOICES).index(int(columns))
        except ValueError:
            index = list(GRID_COLUMN_CHOICES).index(GRID_COLUMNS)
        popup.selectItemAtIndex_(index)

    # -- the strip above the transcript ------------------------------------

    @objc.python_method
    def _chromeWidgets(self):
        """Everything the nib puts in the strip above the transcript.

        Read off the outlets rather than listed per nib: the viewers share
        one hand-authored nib each and not all of them carry all of these --
        the history viewer deliberately has no filter bar.
        """
        return [getattr(self, name, None) for name in
                ('lastMessagesLabel', 'searchMessagesBox',
                 'messageFilterControl', 'showRelatedMessagesButton')]

    @objc.python_method
    def _captureChromeGeometry(self):
        """Measure the strip once, while it is still as the nib drew it.

        Rows are worked out from the frames rather than declared, because
        the nibs disagree about them: the message pane gives the range
        label and the search field a row each, the chat nib sits them side
        by side on one. Widgets whose tops are within a few points of each
        other are one row, and a row is only collapsed when everything on
        it is hidden.
        """
        if self._chrome_rows is not None:
            return True
        output = self.outputView
        container = output.superview() if output is not None else None
        if container is None:
            return False
        height = container.bounds().size.height
        if height <= 0:
            # Framed before the window had a size. The measurements are kept
            # for the life of the conversation, so taking them off a
            # zero-height container would be wrong for good.
            return False
        output_frame = output.frame()
        output_top = output_frame.origin.y + output_frame.size.height
        entries = []
        for widget in self._chromeWidgets():
            # Compared with != rather than 'is not': these are bridged
            # objects, and identity of two proxies for the same view is not
            # something to rest a layout on.
            if widget is None or widget.superview() != container:
                continue
            frame = widget.frame()
            if frame.origin.y < output_top:
                # Not in the strip: the spinner and the "loading" line sit
                # over the transcript itself.
                continue
            entries.append((frame.origin.y + frame.size.height, widget, frame))
        if not entries:
            return False
        entries.sort(key=lambda entry: entry[0], reverse=True)

        rows = []
        for top, widget, frame in entries:
            if rows and abs(rows[-1]['top'] - top) <= 6.0:
                row = rows[-1]
                row['bottom'] = min(row['bottom'], frame.origin.y)
                row['widgets'].append((widget, frame.origin.y))
            else:
                rows.append({'top': top, 'bottom': frame.origin.y,
                             'widgets': [(widget, frame.origin.y)]})
        # What each row costs if it goes: its own height plus the gap under
        # it, down to the next row or to the transcript.
        for index, row in enumerate(rows):
            below = rows[index + 1]['top'] if index + 1 < len(rows) else output_top
            row['cost'] = max(row['top'] - below, 0.0)
        self._chrome_rows = rows
        self._chrome_ref_height = height
        self._chrome_output_inset = max(height - output_top, 0.0)
        BlinkLogger().log_debug('Transcript chrome: %d row(s) over a %.0fpt inset'
                                % (len(rows), self._chrome_output_inset))
        return True

    @objc.python_method
    def setChromeAccessory(self, view):
        """Show a control of the message pane left of the search field (the calendar, as on
        Blink Qt). The one view moves to whichever conversation is on screen."""
        self._chrome_accessory = view
        self._placeChromeAccessory()

    @objc.python_method
    def _placeChromeAccessory(self):
        view = self._chrome_accessory
        search = self.searchMessagesBox
        if view is None or search is None:
            return
        parent = search.superview()
        if parent is None:
            return
        try:
            if view.superview() is not parent:
                view.removeFromSuperview()
                parent.addSubview_(view)
            frame = search.frame()
            if self._search_left is None:
                self._search_left = frame.origin.x
            width, height = view.frame().size.width, view.frame().size.height
            left = self._search_left + width + 6.0
            if abs(frame.origin.x - left) > 0.5:
                search.setFrame_(NSMakeRect(left, frame.origin.y,
                                            max(frame.size.width - (left - frame.origin.x), 60.0),
                                            frame.size.height))
                frame = search.frame()
            view.setFrame_(NSMakeRect(self._search_left,
                                      frame.origin.y + (frame.size.height - height) / 2.0,
                                      width, height))
            view.setAutoresizingMask_(NSViewMaxXMargin | NSViewMinYMargin)
            view.setHidden_(bool(search.isHidden()))
        except Exception as e:
            BlinkLogger().log_error('Cannot place the calendar by the search field: %s' % e)

    @objc.python_method
    def _layoutHistoryChrome(self):
        """Give the strip only the rows it is actually using.

        The nib places the range label, the search field and the filter
        chips at fixed heights with the transcript filling what is left
        under them, so a row that hides leaves its space behind it -- an
        empty band over the chips in every conversation with nothing to say
        about its history yet. Each row whose widgets are all hidden is
        collapsed here, the rows under it move up into the space, and the
        transcript grows to take the rest.
        """
        if not self._captureChromeGeometry():
            return
        output = self.outputView
        container = output.superview()
        if container is None:
            return
        try:
            height = container.bounds().size.height
            if height <= 0:
                return
            collapsed = 0.0
            shown = 0
            for row in self._chrome_rows:
                if not [widget for widget, _y in row['widgets']
                        if not widget.isHidden()]:
                    collapsed += row['cost']
                    continue
                shown += 1
                for widget, y in row['widgets']:
                    frame = widget.frame()
                    widget.setFrame_(NSMakeRect(
                        frame.origin.x,
                        y + (height - self._chrome_ref_height) + collapsed,
                        frame.size.width, frame.size.height))

            # Nothing left up there: the transcript takes the padding over
            # the first row as well.
            inset = 0.0 if not shown else max(self._chrome_output_inset - collapsed, 0.0)
            frame = output.frame()
            wanted = max(height - inset - frame.origin.y, 1.0)
            if abs(frame.size.height - wanted) > 0.5:
                output.setFrame_(NSMakeRect(frame.origin.x, frame.origin.y,
                                            frame.size.width, wanted))
            if self._chrome_applied != (collapsed, shown):
                self._chrome_applied = (collapsed, shown)
                BlinkLogger().log_debug('Transcript chrome: %d row(s) shown, '
                                        '%.0fpt collapsed' % (shown, collapsed))
        except Exception as e:
            BlinkLogger().log_error('Cannot lay the transcript chrome out: %s' % e)
        self._placeChromeAccessory()

    @objc.python_method
    def _layoutFilterRow(self, show_columns):
        """Share the row between the chips and the width picker.

        Springs do the rest: the chips keep a fixed distance from the right
        edge, so widening the window widens them and leaves the picker
        where it is, and the picker itself is pinned to the top right.
        """
        control = self.messageFilterControl
        parent = control.superview() if control is not None else None
        if parent is None:
            return
        if show_columns and self._columns_control is None:
            # Reached before the chips were last rebuilt -- a filter chosen
            # on a bar that was already up.
            self._installGridColumnsControl()
        if show_columns and self._download_all_button is None:
            self._installDownloadAllButton()
        try:
            frame = control.frame()
            width = parent.bounds().size.width
            if self._filter_right_inset is None:
                # Measured once, before anything here has moved the chips:
                # the margin the nib drew, which every later layout keeps.
                self._filter_right_inset = max(width - (frame.origin.x + frame.size.width), 0.0)

            popup = self._columns_control
            show = bool(show_columns) and popup is not None and not control.isHidden()
            if popup is not None:
                popup.setHidden_(not show)

            right = self._filter_right_inset
            # Hoisted out of the branch below: every control in this row is
            # placed right to left against the same gap, and the selection
            # pair is laid out whether or not the width picker was.
            gap = 8.0
            if show:
                popup_frame = popup.frame()
                right += popup_frame.size.width + gap
                popup.setFrame_(NSMakeRect(
                    max(width - self._filter_right_inset - popup_frame.size.width, 0.0),
                    frame.origin.y + (frame.size.height - popup_frame.size.height) / 2.0,
                    popup_frame.size.width, popup_frame.size.height))

            # Only where files do not fetch themselves. In a grid of
            # pictures every cell fills in on its own as it scrolls past,
            # and a button that has nothing to do is a button that teaches
            # the user it does nothing.
            button = self._download_all_button
            show_button = show and self.message_filter == 'video'
            if button is not None:
                button.setHidden_(not show_button)
                if show_button:
                    button_frame = button.frame()
                    right += button_frame.size.width + gap
                    button.setFrame_(NSMakeRect(
                        max(width - right + gap, 0.0),
                        frame.origin.y + (frame.size.height - button_frame.size.height) / 2.0,
                        button_frame.size.width, button_frame.size.height))

            control.setFrame_(NSMakeRect(frame.origin.x, frame.origin.y,
                                         max(width - frame.origin.x - right, 40.0),
                                         frame.size.height))
        except Exception as e:
            BlinkLogger().log_error('Cannot lay the filter row out: %s' % e)

    @objc.python_method
    def _installDownloadAllButton(self):
        """Fetch everything on screen, for the grids that do not fetch.

        A picture fetches itself as it scrolls past; a movie deliberately
        does not once it is a few days old, because a scroll back through a
        year of clips would quietly pull down gigabytes. That leaves a wall
        of films that are not here, and clicking each one is the thing this
        button exists to not do.
        """
        if self._download_all_button is not None:
            return
        control = self.messageFilterControl
        parent = control.superview() if control is not None else None
        if parent is None:
            return
        try:
            button = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 110, 20))
            try:
                from AppKit import NSControlSizeSmall
            except ImportError:
                NSControlSizeSmall = 1
            button.setBezelStyle_(1)            # NSBezelStyleRounded
            button.cell().setControlSize_(NSControlSizeSmall)
            button.setFont_(NSFont.systemFontOfSize_(NSFont.smallSystemFontSize()))
            button.setTitle_(NSLocalizedString("Download all", "Button"))
            button.setToolTip_(NSLocalizedString("Download every file shown here", "Tooltip"))
            button.setAutoresizingMask_(NSViewMinXMargin | NSViewMinYMargin)
            button.setTarget_(self)
            button.setAction_('downloadAllVisible:')
            button.sizeToFit()
            button.setHidden_(True)
            parent.addSubview_(button)
            self._download_all_button = button
        except Exception as e:
            BlinkLogger().log_error('Cannot build the download-all button: %s' % e)

    # -- picking pictures out of the grid ----------------------------------

    @objc.python_method
    def _installSelectionControls(self):
        """The action bar that floats under the grid: how many, and what to do.

        Under the pictures rather than in the filter row, and only while
        something is ticked. The row above is how a selection is MADE --
        which type, how many across -- and putting Delete in it mixed the
        controls that set a thing up with the ones that destroy it. This
        bar belongs to the selection: it appears with the first tick and
        goes with the last.

        Floated over the transcript rather than inserted into the layout:
        the pane's geometry is hand-authored XML shared by three viewers,
        and a real row added to it is three nibs to edit and a composer to
        re-place. A bar pinned over the bottom of the scroll view costs
        none of that and covers nothing anyone is reading -- the newest
        pictures are at the bottom, but so is the composer the user is
        about to leave the grid for.
        """
        if self._selection_bar is not None:
            return
        scrollview = self.outputView
        parent = scrollview.superview() if scrollview is not None else None
        if parent is None:
            return
        try:
            from AppKit import NSControlSizeSmall, NSTextField
        except ImportError:
            return
        try:
            bar = BlinkSelectionActionBar.alloc().initWithFrame_(
                NSMakeRect(0, 0, 240, SELECTION_BAR_H))
            bar.setWantsLayer_(True)
            bar.setLayerContentsRedrawPolicy_(2)   # NSViewLayerContentsRedrawOnSetNeedsDisplay
            bar.setNeedsDisplay_(True)
            # Centred over the bottom of the transcript, and staying there:
            # both side margins flexible so it stays centred, the vertical
            # one fixed to whichever edge the parent counts from.
            # The flexible margins are the ones named. Both sides free
            # horizontally keeps it centred; vertically the margin on the
            # side AWAY from the bottom is the free one, and which side
            # that is depends on where the parent counts from.
            bar.setAutoresizingMask_(NSViewMinXMargin | NSViewMaxXMargin
                                     | (NSViewMinYMargin if parent.isFlipped()
                                        else NSViewMaxYMargin))
            bar.setHidden_(True)

            label = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 90, 16))
            label.setEditable_(False)
            label.setSelectable_(False)
            label.setBordered_(False)
            label.setBezeled_(False)
            label.setDrawsBackground_(False)
            label.setFont_(NSFont.systemFontOfSize_(NSFont.smallSystemFontSize()))
            label.setTextColor_(NSColor.secondaryLabelColor())
            label.setStringValue_('')
            bar.addSubview_(label)

            def build(title, tooltip, action):
                button = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 80, 20))
                button.setBezelStyle_(1)        # NSBezelStyleRounded
                button.cell().setControlSize_(NSControlSizeSmall)
                button.setFont_(NSFont.systemFontOfSize_(NSFont.smallSystemFontSize()))
                button.setTitle_(title)
                button.setToolTip_(tooltip)
                button.setTarget_(self)
                button.setAction_(action)
                button.sizeToFit()
                bar.addSubview_(button)
                return button

            forward = build(NSLocalizedString("Forward\u2026", "Button"),
                            NSLocalizedString("Send everything ticked to somebody else",
                                              "Tooltip"),
                            'forwardSelection:')
            delete = build(NSLocalizedString("Delete", "Button"),
                           NSLocalizedString("Delete everything ticked", "Tooltip"),
                           'deleteSelection:')
            clear = build(NSLocalizedString("Done", "Button"),
                          NSLocalizedString("Untick everything", "Tooltip"),
                          'clearSelection:')

            parent.addSubview_positioned_relativeTo_(bar, 1, scrollview)   # NSWindowAbove
            self._selection_bar = bar
            self._selection_label = label
            self._forward_button = forward
            self._delete_selection_button = delete
            self._clear_selection_button = clear
            BlinkLogger().log_debug('The selection action bar is installed')
        except Exception as e:
            BlinkLogger().log_error('Cannot build the selection action bar: %s' % e)

    @objc.python_method
    def _layoutSelectionBar(self):
        """Place the bar, centred over the bottom of the transcript."""
        bar = self._selection_bar
        scrollview = self.outputView
        parent = scrollview.superview() if scrollview is not None else None
        if bar is None or parent is None:
            return
        try:
            label = self._selection_label
            buttons = [button for button in (self._forward_button,
                                             self._delete_selection_button,
                                             self._clear_selection_button)
                       if button is not None]
            label.sizeToFit()
            width = SELECTION_BAR_PAD + label.frame().size.width
            for button in buttons:
                width += SELECTION_BAR_GAP + button.frame().size.width
            width += SELECTION_BAR_PAD

            out = scrollview.frame()
            x = out.origin.x + max((out.size.width - width) / 2.0, 0.0)
            if parent.isFlipped():
                y = out.origin.y + out.size.height - SELECTION_BAR_BOTTOM - SELECTION_BAR_H
            else:
                y = out.origin.y + SELECTION_BAR_BOTTOM
            bar.setFrame_(NSMakeRect(x, y, width, SELECTION_BAR_H))

            # Inside the bar, left to right. The bar is not flipped, so its
            # own origin is at the bottom left and everything is centred on
            # half its height.
            left = SELECTION_BAR_PAD
            frame = label.frame()
            label.setFrame_(NSMakeRect(left, (SELECTION_BAR_H - frame.size.height) / 2.0,
                                       frame.size.width, frame.size.height))
            left += frame.size.width
            for button in buttons:
                frame = button.frame()
                left += SELECTION_BAR_GAP
                button.setFrame_(NSMakeRect(left,
                                            (SELECTION_BAR_H - frame.size.height) / 2.0,
                                            frame.size.width, frame.size.height))
                left += frame.size.width
        except Exception as e:
            BlinkLogger().log_error('Cannot lay the selection bar out: %s' % e)

    @objc.python_method
    def selectionCount(self):
        """How many tiles are ticked. Asked by the tiles' own menu."""
        return len(self._selection or [])

    @objc.python_method
    def clearSelection(self):
        """Untick everything and put the Delete button away."""
        had = bool(self._selection)
        self._selection = []
        self._selection_anchor = None
        if had:
            self._applySelection()
        self._updateSelectionChrome()

    @objc.python_method
    def _forgetSelected(self, msgid):
        """Drop one id from the selection, for a message that has gone."""
        if not self._selection:
            return
        msgid = str(msgid)
        if msgid in self._selection:
            self._selection.remove(msgid)
            if self._selection_anchor == msgid:
                self._selection_anchor = None
            self._updateSelectionChrome()

    @objc.python_method
    def _updateSelectionChrome(self):
        """Show the action bar and say what it would act on, or hide it."""
        chosen = self.selectionCount()
        if chosen and self._selection_bar is None:
            self._installSelectionControls()
        bar = self._selection_bar
        if bar is None:
            return
        if chosen:
            label = self._selection_label
            if label is not None:
                label.setStringValue_(
                    NSLocalizedString("1 selected", "Label") if chosen == 1
                    else NSLocalizedString("%d selected", "Label") % chosen)
            self._layoutSelectionBar()
        if bool(bar.isHidden()) == bool(chosen):
            bar.setHidden_(not chosen)
            BlinkLogger().log_debug('Selection bar %s' % ('shown' if chosen else 'hidden'))

    @objc.python_method
    def _selectableIds(self):
        """The ids on screen, in the order the grid draws them.

        Drawing order rather than history order: shift-click means
        "everything between these two tiles", and between is a thing the
        wall says. Hidden views and dividers are left out for the same
        reason -- neither is a cell anyone can tick.
        """
        ids = []
        if self.messageListView is None:
            return ids
        for view in self.messageListView.subviews():
            if view.isHidden() or self._isDivider(view):
                continue
            msgid = getattr(view, 'msgid', None)
            if msgid:
                ids.append(str(msgid))
        return ids

    @objc.python_method
    def _applySelection(self):
        """Put the ticks where the selection says they are."""
        if self.messageListView is None:
            return
        chosen = set(self._selection or [])
        for view in self.messageListView.subviews():
            if not hasattr(view, 'selected'):
                continue
            selected = str(getattr(view, 'msgid', '') or '') in chosen
            if bool(view.selected) != selected:
                view.selected = selected
                view.setNeedsDisplay_(True)

    @objc.python_method
    def bubbleGridIsActive(self):
        """Whether the transcript is a grid now. Asked by a bubble before it
        takes a press as a tick, so a stale grid_mode cannot select."""
        return self.message_filter in GRID_CATEGORIES

    @objc.python_method
    def bubbleDidToggleSelection(self, msgid, extend=False):
        """A checkbox was clicked. Shift extends from the last plain tick.

        An extend only ever ADDS: dragging a range over something already
        ticked and having it disappear is the behaviour every file browser
        was careful not to have.
        """
        if not msgid:
            return
        if self._selection is None:
            self._selection = []
        msgid = str(msgid)
        if extend and self._selection_anchor:
            ids = self._selectableIds()
            try:
                first = ids.index(self._selection_anchor)
                last = ids.index(msgid)
            except ValueError:
                first = last = None
            if first is not None:
                if first > last:
                    first, last = last, first
                added = 0
                for candidate in ids[first:last + 1]:
                    if candidate not in self._selection:
                        self._selection.append(candidate)
                        added += 1
                BlinkLogger().log_info('Ticked %d more; %d picture(s) ticked'
                                       % (added, len(self._selection)))
                self._applySelection()
                self._updateSelectionChrome()
                return
        if msgid in self._selection:
            self._selection.remove(msgid)
        else:
            self._selection.append(msgid)
            self._selection_anchor = msgid
        BlinkLogger().log_info('%d picture(s) ticked' % len(self._selection))
        self._applySelection()
        self._updateSelectionChrome()

    @objc.python_method
    def _isOutgoing(self, msgid):
        if self.messageListView is None:
            return False
        bubble = self.messageListView.viewForMessageId_(self._strip_c(msgid))
        return str(getattr(bubble, 'direction', '') or '') == 'outgoing'

    @objc.IBAction
    def clearSelection_(self, sender):
        self.clearSelection()

    @objc.IBAction
    def deleteSelection_(self, sender):
        self.deleteSelectedMessages()

    @objc.python_method
    def selectedFileDrag(self):
        """(paths, images, missing) for every ticked tile, in grid order.

        Grid order rather than the order they were ticked: a stack of eight
        arrives at the other end in the order the user was looking at.

        Only files that are on this disc. A drag cannot wait for a
        download, so `missing` counts what stays behind and the caller says
        so -- carrying five of eight without a word is the one outcome
        nobody could have predicted from the gesture.
        """
        paths, images, missing = [], [], 0
        if self.messageListView is None or not self._selection:
            return paths, images, missing
        chosen = set(self._selection)
        for view in self.messageListView.subviews():
            msgid = str(getattr(view, 'msgid', '') or '')
            if msgid not in chosen or view.isHidden():
                continue
            path = getattr(view, 'media_path', None)
            if not path or not os.path.exists(path):
                missing += 1
                continue
            paths.append(path)
            try:
                images.append(view._dragImage())
            except Exception:
                images.append(None)
        return paths, images, missing

    @objc.python_method
    def noteUndraggedFiles(self, missing):
        """Say in the transcript what a drag could not carry."""
        try:
            self.showSystemMessage(
                NSLocalizedString("1 file is still on the server and was not "
                                  "included", "Label") if missing == 1
                else NSLocalizedString("%d files are still on the server and were "
                                       "not included", "Label") % missing,
                ISOTimestamp.now())
        except Exception as e:
            BlinkLogger().log_debug('Cannot report the files left behind: %s' % e)

    @objc.python_method
    def _fetchSelectedFiles(self):
        """Start fetching every ticked file that is not here yet.

        Forwarding is not a drag: it can afford to go and get what it is
        about to send. It does not WAIT for them -- the fetches land in
        their own time and the bubbles fill in -- so what this buys is a
        second Forward that has everything.
        """
        if self.messageListView is None or not self._selection:
            return 0
        chosen = set(self._selection)
        asked = 0
        for view in self.messageListView.subviews():
            if str(getattr(view, 'msgid', '') or '') not in chosen:
                continue
            path = getattr(view, 'media_path', None)
            if path and os.path.exists(path):
                continue
            if self.fetchMediaForBubble(view, force=True):
                asked += 1
        if asked:
            BlinkLogger().log_info('Forward: fetching %d ticked file(s) that are not '
                                   'on this computer yet' % asked)
        return asked

    @objc.python_method
    def _recentConversations(self, limit=FORWARD_RECENTS):
        """(uri, name) for the conversations most recently spoken in.

        The people someone forwards to are the people they are already
        talking to, in the order the contact list already sorts them --
        which is what makes a menu the right shape for this rather than a
        contact picker nobody asked to open.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            times = dict(SMSWindowManager().last_message_times)
        except Exception as e:
            BlinkLogger().log_error('Cannot read the recent conversations: %s' % e)
            return []
        here = str(getattr(self.delegate, 'remote_uri', '') or '').lower()
        entries = []
        for uri, when in times.items():
            uri = str(uri or '')
            if not uri or uri.lower() == here:
                # Not back into the conversation the pictures came out of:
                # that is the round trip the transcript already refuses on
                # a drag.
                continue
            entries.append((str(when or ''), uri))
        entries.sort(reverse=True)
        recents = []
        for _when, uri in entries[:limit]:
            recents.append((uri, self._displayNameForURI(uri) or uri))
        return recents

    @objc.python_method
    def _displayNameForURI(self, uri):
        try:
            from AppKit import NSApp
            contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(uri)
        except Exception:
            return None
        name = getattr(contact, 'name', None) if contact is not None else None
        return str(name) if name else None

    @objc.python_method
    def _addForwardTargets(self, menu, recents, payload):
        """One item per recent conversation, each carrying what to send."""
        for uri, name in recents:
            item = menu.addItemWithTitle_action_keyEquivalent_(
                '%s (%s)' % (name, uri) if name != uri else uri,
                "forwardSelectionToContact:", "")
            item.setIndentationLevel_(1)
            item.setTarget_(self)
            chosen = dict(payload)
            chosen['uri'] = uri
            item.setRepresentedObject_(chosen)

    @objc.python_method
    def bubbleDidRequestForward(self, msgid, bubble, anchor=None):
        """Forward one message, from its own menu.

        A file goes the way a ticked set does, through the contact list's
        drop path. Text opens the chosen conversation with the words in its
        composer: the user sees what is about to go and to whom, and can
        say why before pressing Return.
        """
        if bubble is None:
            return
        payload = None
        if getattr(bubble, 'transfer_meta', None) is not None:
            path = getattr(bubble, 'media_path', None)
            if not path or not os.path.exists(path):
                fetching = self.fetchMediaForBubble(bubble, force=True)
                BlinkLogger().log_info('Forward %s: the file is not on this computer%s'
                                       % (msgid, ', fetching it' if fetching else ''))
                try:
                    self.showSystemMessage(
                        NSLocalizedString("The file is still on the server; forward it "
                                          "again once it has downloaded", "Label")
                        if fetching else
                        NSLocalizedString("The file is not on this computer and cannot "
                                          "be forwarded", "Label"),
                        ISOTimestamp.now())
                except Exception as e:
                    BlinkLogger().log_debug('Cannot report the file left behind: %s' % e)
                return
            payload = {'filenames': [path], 'selection': False}
            heading = NSLocalizedString("Forward file to", "Menu item")
        else:
            text = (plain_text(getattr(bubble, 'content', '') or '',
                               getattr(bubble, 'is_html', False)) or '').strip()
            if not text:
                return
            payload = {'text': text, 'selection': False}
            heading = NSLocalizedString("Forward message to", "Menu item")

        recents = self._recentConversations()
        if not recents:
            BlinkLogger().log_info('Nothing to forward to: no other conversation is known')
            return
        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        menu.addItemWithTitle_action_keyEquivalent_(heading, "", "").setEnabled_(False)
        self._addForwardTargets(menu, recents, payload)
        try:
            if anchor is None:
                from AppKit import NSEvent
                point = bubble.window().convertPointFromScreen_(NSEvent.mouseLocation())
                anchor = bubble.convertPoint_fromView_(point, None)
            menu.popUpMenuPositioningItem_atLocation_inView_(None, anchor, bubble)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the forward menu: %s' % e)

    @objc.IBAction
    def forwardSelection_(self, sender):
        """Offer the ticked files to somebody else.

        The menu is built from the conversations rather than from the
        address book: forwarding goes to a conversation, and a list of
        everyone this account has ever known is a list to scroll rather
        than to choose from. Anyone not in it is still reachable by
        dragging the selection onto their row, which now carries the whole
        set.
        """
        paths, _images, missing = self.selectedFileDrag()
        if missing:
            self._fetchSelectedFiles()
        if not paths:
            BlinkLogger().log_info('Nothing to forward: none of the %d ticked file(s) '
                                   'are on this computer' % self.selectionCount())
            self.noteUndraggedFiles(missing or self.selectionCount())
            return

        recents = self._recentConversations()
        if not recents:
            BlinkLogger().log_info('Nothing to forward to: no other conversation is known')
            return

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        heading = menu.addItemWithTitle_action_keyEquivalent_(
            (NSLocalizedString("Forward 1 file to", "Menu item") if len(paths) == 1
             else NSLocalizedString("Forward %d files to", "Menu item") % len(paths)),
            "", "")
        heading.setEnabled_(False)
        self._addForwardTargets(menu, recents, {'filenames': paths})
        if missing:
            note = menu.addItemWithTitle_action_keyEquivalent_(
                (NSLocalizedString("1 more is still downloading", "Menu item")
                 if missing == 1
                 else NSLocalizedString("%d more are still downloading", "Menu item")
                 % missing), "", "")
            note.setEnabled_(False)
        try:
            from AppKit import NSEvent, NSLeftMouseUp
            from Foundation import NSDate
            view = sender if hasattr(sender, 'window') else self.messageListView
            point = view.window().convertScreenToBase_(NSEvent.mouseLocation())
            event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                NSLeftMouseUp, point, 0, NSDate.timeIntervalSinceReferenceDate(),
                view.window().windowNumber(), view.window().graphicsContext(), 0, 1, 0)
            NSMenu.popUpContextMenu_withEvent_forView_(menu, event, view)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the forward menu: %s' % e)

    def forwardSelectionToContact_(self, sender):
        """Send the ticked files into another conversation.

        Through the contact list's own drop path, deliberately: that is
        where the account is resolved, where upload and file transfer are
        chosen between, and where the preview panel lives. Forwarding is a
        drop onto a contact that the user did not have to aim.
        """
        chosen = sender.representedObject()
        uri = str(chosen.get('uri') or '')
        filenames = list(chosen.get('filenames') or [])
        text = str(chosen.get('text') or '')
        if not uri or not (filenames or text):
            return
        try:
            from AppKit import NSApp
            from ContactListModel import BonjourBlinkContact
            from sipsimple.account import BonjourAccount
            controller = NSApp.delegate().contactsWindowController
            model = controller.model
            contact = controller.getFirstContactMatchingURI(uri)
        except Exception as e:
            BlinkLogger().log_error('Cannot reach the contact list to forward: %s' % e)
            return
        if contact is None:
            BlinkLogger().log_error('Cannot forward to %s: no contact row for it' % uri)
            return
        if text:
            self._forwardTextToContact(controller, contact, uri, text)
            return
        account = (BonjourAccount() if isinstance(contact, BonjourBlinkContact)
                   else model.accountForDroppedFiles(contact))
        if account is None:
            BlinkLogger().log_error('Cannot forward to %s: no account can reach it' % uri)
            return
        BlinkLogger().log_info('Forwarding %d file(s) to %s on %s'
                               % (len(filenames), uri, account.id))
        try:
            model.sendDroppedFiles(self.messageListView, account, contact, filenames)
        except Exception as e:
            BlinkLogger().log_error('Cannot forward %d file(s) to %s: %s'
                                    % (len(filenames), uri, e))
            return
        if chosen.get('selection', True):
            self.clearSelection()

    @objc.python_method
    def _forwardTextToContact(self, controller, contact, uri, text):
        """Open the conversation with `contact` and leave `text` in its
        composer, the way the contact list's Send Message opens one."""
        try:
            from ContactListModel import BonjourBlinkContact
            from sipsimple.account import BonjourAccount
            from SMSWindowManager import SMSWindowManager
            from util import normalize_sip_uri_for_outgoing_session
            manager = SMSWindowManager()
            instance_id = None
            if isinstance(contact, BonjourBlinkContact):
                account = BonjourAccount()
                target = contact.uri
                instance_id = contact.id
            else:
                account = controller.messagingAccountFor(controller.activeAccount(), contact)
                if account is None:
                    controller.reportNoMessagingAccount(contact.name or uri)
                    return
                target = manager.messageURIForContact(contact) or uri
            target = normalize_sip_uri_for_outgoing_session(target, account)
            if not target:
                BlinkLogger().log_error('Cannot forward to %s: not a usable address' % uri)
                return
            viewer = manager.getWindow(target, contact.name, account, focusTab=True,
                                       instance_id=instance_id, selected_contact=contact)
        except Exception as e:
            BlinkLogger().log_error('Cannot open the conversation with %s to forward: %s'
                                    % (uri, e))
            return
        input_text = None
        try:
            input_text = viewer.chatViewController.inputText
        except AttributeError:
            pass
        if input_text is None:
            BlinkLogger().log_error('Cannot forward to %s: the conversation has no composer'
                                    % uri)
            return
        BlinkLogger().log_info('Forwarding %d character(s) to %s on %s, in the composer'
                               % (len(text), target, account.id))
        input_text.setString_(text)
        input_text.didChangeText()
        input_text.setSelectedRange_((len(text), 0))
        window = input_text.window()
        if window is not None:
            window.makeKeyAndOrderFront_(None)
            window.makeFirstResponder_(input_text)

    @objc.python_method
    def deleteSelectedMessages(self):
        """Delete every ticked picture, once the user has said so out loud.

        One panel for the whole selection rather than one per picture: a
        wall of photographs is exactly the case where being asked forty
        times is the same as not being asked at all.
        """
        msgids = list(self._selection or [])
        if not msgids:
            return
        outgoing = set(msgid for msgid in msgids if self._isOutgoing(msgid))
        remote = self._confirmDeleteSelection(len(msgids), len(outgoing))
        if remote is None:
            return                      # cancelled
        delete = getattr(self.delegate, 'delete_message', None)
        removed = 0
        for msgid in msgids:
            # Nothing may go on playing out of a message being removed --
            # the file underneath it is about to be gone.
            AudioPlayback().stop_for_key(str(msgid))
            VideoPlayback().stop_for_key(str(msgid))
            if delete is None:
                # No delegate to delete through -- the history viewer. The
                # tile still goes; the row is not ours to remove.
                self.removeMessage(msgid)
                removed += 1
                continue
            # Remotely only where it can be. The other end accepts a
            # removal for a message this account sent and for nothing else,
            # so a mixed selection takes theirs off this computer and ours
            # off both, rather than refusing the whole thing.
            local = not (remote and msgid in outgoing)
            try:
                delete(msgid, local=local)
                removed += 1
            except TypeError:
                # A delegate from before the local/remote split. Its delete
                # sends the removal on, so it is only safe for the answer
                # the user actually gave.
                if not local:
                    delete(msgid)
                    removed += 1
                else:
                    BlinkLogger().log_error('This conversation cannot delete a message '
                                            'without telling the other side; %s was kept'
                                            % msgid)
            except Exception as e:
                BlinkLogger().log_error('Cannot delete %s: %s' % (msgid, e))
        BlinkLogger().log_info('Deleted %d of %d ticked message(s)%s'
                               % (removed, len(msgids),
                                  ' here and on the other side' if remote
                                  else ' on this computer'))
        self.clearSelection()
        if self.messageListView is not None:
            self._pruneOrphanDividers()
            self.messageListView.layoutMessages()
        self.setNeedsFilterRebuild()
        self.setNeedsHistoryChrome()

    @objc.python_method
    def _confirmDeleteSelection(self, count, outgoing):
        """Ask about the whole selection. None to cancel, or delete remotely.

        The tick is offered for the messages this account sent, and it says
        how many of them there are: a selection of forty pictures of which
        three are ours must not read as an offer to clear the other side's
        transcript.
        """
        peer, icon_path = self._peerIdentity()
        try:
            alert = NSAlert.alloc().init()
            try:
                from Avatars import avatar_image
                avatar = avatar_image(icon_path, peer, 64.0)
                if avatar is not None:
                    alert.setIcon_(avatar)
            except Exception as e:
                BlinkLogger().log_debug('No avatar on the delete panel: %s' % e)

            alert.setMessageText_(
                NSLocalizedString("Delete this message?", "Window title") if count == 1
                else NSLocalizedString("Delete %d messages?", "Window title") % count)
            alert.setInformativeText_(
                NSLocalizedString("They will be removed from your conversation with %s on "
                                  "this computer. This cannot be undone.", "Label") % peer
                if peer else
                NSLocalizedString("They will be removed from this conversation on this "
                                  "computer. This cannot be undone.", "Label"))
            alert.addButtonWithTitle_(NSLocalizedString("Delete", "Button"))
            alert.addButtonWithTitle_(NSLocalizedString("Cancel", "Button"))

            checkbox = None
            # No remote copy to delete in a conversation with ourselves.
            if outgoing and not self._isConversationWithSelf():
                try:
                    from AppKit import NSSwitchButton
                except ImportError:
                    NSSwitchButton = 3
                if outgoing == count:
                    title = (NSLocalizedString("Delete them for %s too", "Label") % peer
                             if peer else
                             NSLocalizedString("Delete from the other side too", "Label"))
                else:
                    title = (NSLocalizedString("Delete the %d you sent for %s too", "Label")
                             % (outgoing, peer) if peer else
                             NSLocalizedString("Delete the %d you sent from the other "
                                               "side too", "Label") % outgoing)
                checkbox = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 340, 18))
                checkbox.setButtonType_(NSSwitchButton)
                checkbox.setTitle_(title)
                checkbox.setState_(0)
                alert.setAccessoryView_(checkbox)

            if alert.runModal() != 1000:        # NSAlertFirstButtonReturn
                BlinkLogger().log_debug('Delete of %d ticked message(s) cancelled' % count)
                return None
            return bool(checkbox.state()) if checkbox is not None else False
        except Exception as e:
            # A panel that cannot be shown is not permission to delete.
            BlinkLogger().log_error('Cannot ask about deleting %d message(s): %s' % (count, e))
            return None

    @objc.IBAction
    def downloadAllVisible_(self, sender):
        """Fetch every file in the viewport, whatever the automatic rules say.

        The viewport rather than the page: the automatic rules exist to keep
        scrolling from pulling down the world, and the honest scope for "all"
        is what the user is actually looking at. Scrolling on and clicking
        again takes the next screenful.
        """
        if self.messageListView is None:
            return
        asked = 0
        try:
            visible = self.outputView.documentVisibleRect()
            for view in self.messageListView.subviews():
                if getattr(view, 'transfer_meta', None) is None or view.isHidden():
                    continue
                if not NSIntersectsRect(visible, view.frame()):
                    continue
                if view.media_image is not None or view.media_pending:
                    continue            # here already, or on its way
                if getattr(view, 'media_path', None):
                    continue            # on this disc, just not drawn as a tile
                if self.fetchMediaForBubble(view, force=True):
                    asked += 1
        except Exception as e:
            BlinkLogger().log_error('Cannot download what is on screen: %s' % e)
        BlinkLogger().log_info('Download all: %d file(s) in the viewport asked for' % asked)

    @objc.IBAction
    def gridColumnsChanged_(self, sender):
        try:
            columns = int(sender.selectedItem().representedObject())
        except Exception:
            columns = GRID_COLUMNS
        if columns not in GRID_COLUMN_CHOICES:
            columns = GRID_COLUMNS
        set_preferred_grid_columns(columns)
        BlinkLogger().log_info('Grid width: %d columns' % columns)
        if self.messageListView is None or self.message_filter not in GRID_CATEGORIES:
            return
        self.messageListView.grid_columns = columns
        # Every tile measured again from scratch: the cell is a different
        # width now, and a bubble that keeps the frame it had draws its
        # picture at the size it had there.
        for view in self.messageListView.subviews():
            if hasattr(view, 'invalidateLayout'):
                view.invalidateLayout()
        self.messageListView.layoutMessages()

    @objc.IBAction
    def filterMessages_(self, sender):
        try:
            index = sender.selectedSegment()
            keys = list(self._filter_keys)
            self.message_filter = keys[index] if 0 <= index < len(keys) else None
            BlinkLogger().log_info('Filter chosen: segment %d -> %s'
                                   % (index, self.message_filter or 'all'))
        except Exception as e:
            BlinkLogger().log_error('Cannot read the chosen filter: %s' % e)
            self.message_filter = None
        self.applyMessageFilter()

    @objc.python_method
    @run_in_gui_thread
    def applyMessageFilter(self):
        if self.messageListView is None:
            return
        category = self.message_filter
        grid = category in GRID_CATEGORIES

        # A filter change reloads the page, so nothing that was ticked is
        # still on screen for Delete to act on.
        if self._selection:
            self.clearSelection()

        # The page is fetched BY the filter where the delegate can do it: a
        # conversation holds far more than the fifty messages on screen, and
        # hiding the ones of the wrong type showed an empty grid of a
        # conversation full of pictures. The transcript is emptied and the
        # last fifty of the chosen type are read from SQL instead; the
        # bubbles arrive already knowing they are tiles, because _insert
        # sets grid_mode from this same filter.
        reload_for_category = getattr(self.delegate, 'reload_for_category', None)
        if reload_for_category is not None:
            columns = preferred_grid_columns()
            self.messageListView.grid_columns = columns if grid else 0
            self.messageListView.grid_spacing = grid_spacing_for(category)
            self._layoutFilterRow(grid)
            BlinkLogger().log_info('Filter %s: reloading the newest page of that type%s'
                                   % (category or 'all',
                                      ' as a %d-column grid' % columns if grid else ''))
            reload_for_category(category)
            self.updateHistoryChrome()
            return

        # No delegate to ask -- the history viewer and the old chat window
        # render a fixed set of messages and have no paging of their own, so
        # the filter stays what it always was there: a view of what is
        # already loaded.
        shown = 0
        for view in self.messageListView.subviews():
            hidden = not self.bubbleMatchesFilter(view, category)
            if bool(view.isHidden()) != hidden:
                view.setHidden_(hidden)
            # Set on every bubble, hidden ones included: the mode is part
            # of the layout signature, so a bubble revealed by the next
            # filter change measures itself correctly instead of keeping
            # the shape it had under the last one.
            if bool(getattr(view, 'grid_mode', False)) != grid:
                view.grid_mode = grid
                # Measured again from scratch rather than trusting the
                # layout cache: a tile and a message are different shapes,
                # and a bubble that kept the frame it had as a message
                # draws its picture at the size it had there -- which is
                # what made the tiles look like magnified fragments.
                view.invalidateLayout()
            if not hidden:
                shown += 1
        self.messageListView.grid_columns = preferred_grid_columns() if grid else 0
        self.messageListView.grid_spacing = grid_spacing_for(category)
        self._layoutFilterRow(grid)
        self.messageListView.layoutMessages()
        if grid:
            self._logGridGeometry()
        BlinkLogger().log_info('Filter %s: %d of %d message(s) shown%s'
                               % (category or 'all', shown,
                                  self.messageListView.subviews().count(),
                                  ' as a %d-column grid' % preferred_grid_columns() if grid else ''))
        self.messageListView.scrollToBottom()
        self.setNeedsMediaFetch()
        self.updateHistoryChrome()

    # -- search ------------------------------------------------------------

    _search_timer = None
    SEARCH_DELAY = 0.3              # typing pauses this long before the reload

    @objc.IBAction
    def searchMessages_(self, sender):
        """The search field: the transcript is fetched BY the text.

        As the category filter is: the newest page of matching messages is
        read from SQL and scrolling up pages through the older ones, instead
        of hiding what happens to be loaded -- which found nothing in a long
        conversation whose last fifty messages did not hold the text. A
        renderer without a paging delegate (the history viewer, the old chat
        window) keeps the inherited filter over what is loaded.
        """
        reload_for_category = getattr(self.delegate, 'reload_for_category', None)
        if reload_for_category is None:
            return objc.super(NativeChatViewController, self).searchMessages_(sender)
        if self._search_timer is not None:
            self._search_timer.invalidate()
        self._search_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            self.SEARCH_DELAY, self, 'searchTimerFired:', None, False)

    def searchTimerFired_(self, timer):
        self._search_timer = None
        box = self.searchMessagesBox
        text = (str(box.stringValue()).strip() or None) if box is not None else None
        self.beginSearch(text)

    @objc.python_method
    def beginSearch(self, text):
        """Search the conversation for text (None: show it again).

        As Blink Qt: the transcript is reloaded as the days on which a text
        message contains the text, each day whole, the hits highlighted and
        the newest of them scrolled to; clearing the search reloads the
        newest page. The delegate does the fetching (SMSViewController).
        """
        text = (str(text).strip() or None) if text else None
        if text == self.search_text:
            return
        self.search_text = text
        self.search_hits = frozenset()
        self.search_summary = NSLocalizedString("Searching\u2026", "Label") if text else ''
        BlinkLogger().log_info('Transcript search %s' % (repr(text) if text else 'cleared: back to the newest page'))
        reload_for_category = getattr(self.delegate, 'reload_for_category', None)
        if reload_for_category is not None:
            reload_for_category(self.message_filter)
        self.updateHistoryChrome()

    @objc.python_method
    def applySearchResults(self, text, hit_ids, day_counts, truncated):
        """The searched days are on screen: say what was found, go to the newest hit."""
        hits = frozenset(msgid for msgid in hit_ids
                         if self.messageListView is not None and self.messageListView.viewForMessageId_(msgid) is not None)
        self.search_hits = hits
        count, days = len(hits), len(day_counts)
        if not count:
            summary = NSLocalizedString("No messages contain \u201c%s\u201d", "Label") % text
        else:
            summary = (NSLocalizedString("1 message contains \u201c%s\u201d", "Label") % text if count == 1
                       else NSLocalizedString("%d messages contain \u201c%s\u201d", "Label") % (count, text))
            summary += (NSLocalizedString(", on 1 day", "Label") if days == 1
                        else NSLocalizedString(", on %d days", "Label") % days)
            if truncated:
                summary += NSLocalizedString(" (the newest)", "Label")
        self.search_summary = summary
        self.history_note = ''
        self.updateHistoryChrome()
        self.scrollToNewestSearchHit()

    @objc.python_method
    def scrollToNewestSearchHit(self):
        """The newest hit at the top of the transcript, its day after it (as Blink Qt)."""
        listview = self.messageListView
        if listview is None or not self.search_hits:
            return
        try:
            listview.layoutMessages()       # real frames first: layout is coalesced
            newest = None
            for view in listview.subviews():
                msgid = getattr(view, 'msgid', None)
                if msgid in self.search_hits and not view.isHidden():
                    if newest is None or view.frame().origin.y > newest.frame().origin.y:
                        newest = view
            if newest is None:
                return
            scrollview = listview.enclosingScrollView()
            if scrollview is None:
                return
            clipview = scrollview.contentView()
            visible = clipview.documentVisibleRect().size.height
            top = max(0.0, min(newest.frame().origin.y - 8.0, listview.frame().size.height - visible))
            clipview.scrollToPoint_((0.0, top))
            scrollview.reflectScrolledClipView_(clipview)
        except Exception as e:
            BlinkLogger().log_error('Cannot scroll to the newest search hit: %s' % e)

    @objc.python_method
    def markFound(self, msgid):
        self._setBubbleFlag(msgid, 'found', True)

    @objc.python_method
    def unmarkFound(self, msgid):
        self._setBubbleFlag(msgid, 'found', False)

    @objc.python_method
    def htmlBoxVisible(self, msgid):
        self._setBubbleHidden(msgid, False)

    @objc.python_method
    def htmlBoxHidden(self, msgid):
        self._setBubbleHidden(msgid, True)

    @objc.python_method
    def _setBubbleFlag(self, msgid, attr, value):
        if self.messageListView is None:
            return
        bubble = self.messageListView.viewForMessageId_(self._strip_c(msgid))
        if bubble is None:
            return
        if getattr(bubble, attr, None) != value:
            setattr(bubble, attr, value)
            bubble.invalidateLayout()

    @objc.python_method
    def _setBubbleHidden(self, msgid, hidden):
        if self.messageListView is None:
            return
        bubble = self.messageListView.viewForMessageId_(self._strip_c(msgid))
        if bubble is None:
            return
        if bool(bubble.isHidden()) != bool(hidden):
            bubble.setHidden_(hidden)
            self.messageListView.layoutMessages()

    @objc.python_method
    def _strip_c(self, msgid):
        # inherited search code calls these with 'c%s' % msgid, an id that
        # never existed in the WebView DOM either (so search-hiding was a
        # no-op there). Accept both spellings.
        msgid = str(msgid)
        if self.messageListView.viewForMessageId_(msgid) is not None:
            return msgid
        if msgid.startswith('c'):
            return msgid[1:]
        return msgid

    # -- scrolling ---------------------------------------------------------

    def boundsDidChange_(self, notification):
        self.setNeedsMediaFetch()
        """Feed the inherited scroll-back state machine.

        NSScrollView's clip view origin goes negative during elastic
        overscroll at the top, exactly like document.body.scrollTop did in
        the WebView, so isScrolling_ is used unchanged.
        """
        try:
            origin_y = notification.object().bounds().origin.y
        except Exception:
            return
        if not self._user_scrolled_up:
            self._noteUserScroll(origin_y)
        self.isScrolling_(origin_y)

    @objc.python_method
    def _noteUserScroll(self, origin_y):
        """Arm the scroll-back hint once the user has scrolled up.

        Only a scroll the user made counts: the clip view also moves when a
        page lands, when the transcript pins itself to the bottom and when a
        reply reveals its original, and none of those are the user asking
        for older messages. A wheel or trackpad event, or a drag on the
        scroller, that leaves the view off the bottom -- or pulls past the
        top of a transcript too short to scroll -- is.
        """
        try:
            from AppKit import NSApp
            event = NSApp.currentEvent()
            kind = int(event.type()) if event is not None else -1
        except Exception:
            return
        # NSEventTypeScrollWheel = 22, NSEventTypeLeftMouseDragged = 6
        if kind not in (22, 6):
            return
        listview = self.messageListView
        at_bottom = listview.isScrolledToBottom() if listview is not None else True
        if at_bottom and origin_y >= 0:
            return
        self._user_scrolled_up = True
        BlinkLogger().log_debug('User scrolled up: the scroll-back hint may show')
        self.setNeedsHistoryChrome()

    @objc.python_method
    def scrollToBottom(self):
        if self.messageListView is not None:
            self.messageListView.scrollToBottom()

    @objc.python_method
    def scrollToId(self, id):
        if self.messageListView is not None:
            self.messageListView.scrollToMessageId_(str(id))
