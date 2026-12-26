# Copyright (C) 2009-2026 AG Projects. See LICENSE for details.
#

from AppKit import (NSApp,
                    NSEventTrackingRunLoopMode,
                    NSFontAttributeName,
                    NSForegroundColorAttributeName,
                    NSRectFill,
                    NSWorkspace)

from Foundation import (NSBundle,
                        NSColor,
                        NSDate,
                        NSDictionary,
                        NSFont,
                        NSImage,
                        NSLocalizedString,
                        NSMakePoint,
                        NSMakeRange,
                        NSMakeSize,
                        NSMaxX,
                        NSObject,
                        NSRunLoopCommonModes,
                        NSRunLoop,
                        NSSplitView,
                        NSString,
                        NSTimer,
                        NSWorkspace,
                        NSURL)
import objc
import os
import pgpy
import uuid

import datetime
import hashlib
import ast
import re
import tempfile
import time
import json

from binascii import unhexlify, hexlify
from application.notification import IObserver, NotificationCenter, NotificationData
from application.python import Null
from application.python.queue import EventQueue
from application.system import host
from dateutil.parser._parser import ParserError as DateParserError
from zope.interface import implementer
from resources import ApplicationData

from otr import OTRTransport, OTRState, SMPStatus
from otr.exceptions import IgnoreMessage, UnencryptedMessage, EncryptedMessageError, OTRError, OTRFinishedError

from sipsimple.account import Account, BonjourAccount
from sipsimple.core import Message, FromHeader, ToHeader, RouteHeader, Header, SIPURI, Route
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.lookup import DNSLookup, DNSLookupError
from sipsimple.payloads import ParserError
from sipsimple.payloads.iscomposing import IsComposingDocument, IsComposingMessage, State, LastActive, Refresh, ContentType
from sipsimple.payloads.imdn import IMDNDocument, DisplayNotification, DeliveryNotification
from sipsimple.streams.msrp.chat import CPIMPayload, SimplePayload, CPIMParserError, CPIMHeader, ChatIdentity, OTREncryption, CPIMNamespace
from sipsimple.threading.green import run_in_green_thread
from sipsimple.util import ISOTimestamp

from pgpy.constants import PubKeyAlgorithm, KeyFlags, HashAlgorithm, SymmetricKeyAlgorithm, CompressionAlgorithm

from BlinkLogger import BlinkLogger
from ChatViewController import MSG_STATE_SENDING, MSG_STATE_SENT, MSG_STATE_DELIVERED, MSG_STATE_FAILED, MSG_STATE_DISPLAYED, MSG_STATE_FAILED_LOCAL, MSG_STATE_DEFERRED
from HistoryManager import ChatHistory
from HistoryManager import CONVERSATION_MEDIA_TYPES
from MessageHost import (FILE_TRANSFER_CONTENT_TYPE,
                         CALL_CONTENT_TYPE, call_record, call_summary,
                         this_device_id,
                         call_recording_envelope,
                         is_renderable_content_type, peaks_metadata,
                         pgp_plaintext, pgp_plaintext_bytes,
                         peaks_envelope, reply_envelope, reply_metadata,
                         label_envelope, label_metadata,
                         load_trace_key, load_trace_mark, load_trace_note,
                         load_trace_label, load_trace_arm, load_trace_finish,
                         load_trace_buckets_to, load_trace_tick,
                         load_trace_bucket)
from SylkLocation import (LOCATION_CONTENT_TYPE, LEGACY_LOCATION_CONTENT_TYPE,
                          append_track_point,
                          bubble_id as location_bubble_id, ended_label,
                          location_payload, location_request_envelope,
                          merge_location_bodies, one_shot_envelope,
                          row_metadata, session_bubble_ids, storable_envelope,
                          system_note)
from util import active_account_uris, format_identity_to_string, html2txt, otr_enabled_for_account, pgp_enabled_for_account, sipuri_components_from_string, run_in_gui_thread
from util import pstn_uri_spellings_for_accounts, wait_for_thread
from ChatOTR import ChatOtrSmp
import SMSWindowManager

# OpenPGP settings compatible with Sylk client
pgpOptions = {'cipher': 'aes256',
              'compression': 'zlib',
              'hash': 'sha512',
              'RSABits': 4096,
              'compressionLevel': 5
}

MAX_MESSAGE_LENGTH = 16000

# A MESSAGE the far side answered with one of these is worth sending again:
# a timeout, or the server saying it could not handle it right now. Every
# other answer -- 404, 403, 488, 6xx -- is about the message or the address
# and will be the same answer next time.
RETRIABLE_SEND_CODES = frozenset((408, 500, 502, 503, 504))
# How many times such a message is tried before it is marked failed for
# good, and the wait before each retry: 30 s doubling, at most 15 minutes,
# which puts the last try about 45 minutes after the first.
MAX_SEND_ATTEMPTS = 8
SEND_RETRY_FIRST = 30.0
SEND_RETRY_MAX = 900.0
# How much of the original fits on the one line above the composer. The
# bubble's quote gets three lines; this is a reminder of what is being
# answered, not the message itself.
REPLY_HINT_CHARS = 80

# Machinery, not conversation: key exchange, receipts, typing notices and the
# server-side API calls. A failure to deliver one of these is not something
# the user did or can act on, so it never becomes a red bubble or a system
# note in the transcript.
CONTROL_CONTENT_TYPES = frozenset((
    'application/sylk-api-pgp-key-lookup',
    'application/sylk-api-token',
    'application/sylk-api-message-remove',
    'application/sylk-api-conversation-read',
    'application/sylk-api-conversation-remove',
    'application/sylk-conversation-read',
    'application/sylk-conversation-remove',
    'application/sylk-message-remove',
    # "The addressbook changed, refetch it". Pure control: it is sent straight
    # from the window manager and answered there, so it should never reach a
    # viewer at all -- it is listed here so that if it ever does, nothing
    # renders it, stores it, or acknowledges it.
    'application/sylk-addressbook-update',
    # "My other device is exporting its data". Answered by the window
    # manager with the Data import panel; never a message.
    'application/sylk-data-export',
    # Account storage changed (contact avatars); handled by AccountStorage.
    'application/sylk-storage-changed',
    'text/pgp-public-key',
    'text/pgp-private-key',
))


# Everything OTR puts on the wire begins with "?OTR": the base64 ciphertext
# ("?OTR:....."), the version query that opens a session ("?OTRv3?  I would
# like to start an Off-the-Record private conversation..."), the plain
# tagged-plaintext notice, protocol errors ("?OTR Error:...") and the
# fragment envelopes ("?OTR|1234|5678,1,3,....,").
#
# None of it is content. The OTR session normally swallows it before it ever
# reaches the transcript, but two paths bypass the session: a message
# replicated from another of my own devices is handed straight through, and
# a message replayed out of history was stored before anyone could decide.
# Both used to surface the raw handshake as if the other party had typed it.
OTR_WIRE_PREFIX = '?OTR'


# Addresses that stand in for one we do not have: a Bonjour neighbour who is
# not on the network, and a conversation reopened from the last-messages list.
# They exist to be parsed by code that needs a SIPURI; nothing is filed under
# them and nothing can be sent to them.
# Hosts that mean "this address exists to be parsed, not dialled".
# bonjour.local is the current form (sip:<instance id>@bonjour.local); the
# loopback pair is what older builds wrote and still sits in stored rows.
_PLACEHOLDER_HOSTS = ('bonjour.local', '127.0.0.1', 'localhost')


def pgp_key_problem(key):
    """None if a message can be encrypted to `key`, otherwise why not.

    Asked when a key is loaded, so that a key we can parse but not use --
    no subkey flagged for encryption, one that is revoked or expired, an
    algorithm pgpy cannot encrypt to -- is treated as no key at all, and
    a failure inside a real encrypt() can only be a bug. The probe is a
    real encryption of a few bytes, so it fails exactly where a message
    would.
    """
    if key is None:
        return 'no key'
    try:
        if key.is_expired:
            return 'the key expired on %s' % key.expires_at
    except Exception:
        pass
    try:
        key.encrypt(pgpy.PGPMessage.new('probe'), cipher=SymmetricKeyAlgorithm.AES256)
    except Exception as e:
        return '%s: %s' % (e.__class__.__name__, e)
    return None


def is_placeholder_uri(uri):
    text = str(uri or '')
    for scheme in ('sips:', 'sip:'):
        if text.lower().startswith(scheme):
            text = text[len(scheme):]
            break
    host = text.split('@')[-1].split(';')[0].split(':')[0].strip().lower()
    return host in _PLACEHOLDER_HOSTS


def is_otr_wire_text(content):
    """Whether this body is OTR protocol traffic rather than a message."""
    if content is None:
        return False
    if isinstance(content, bytes):
        try:
            content = content.decode('utf-8', 'replace')
        except Exception:
            return False
    if not isinstance(content, str):
        return False
    return content.lstrip()[:4].upper() == OTR_WIRE_PREFIX


def is_file_transfer_notice(content_type, content):
    """Whether this is SylkServer's plain text notice of a file transfer,
    "File transfer available at <url> (size)". The server sends it to the
    other party and to the sender's own devices for clients that cannot show
    a transfer; the transfer itself arrives as a message of its own, so the
    notice is dropped (sylk-mobile does the same)."""
    if str(content_type or '').lower() != 'text/plain' or content is None:
        return False
    if isinstance(content, bytes):
        content = content.decode('utf-8', 'replace')
    if not isinstance(content, str):
        return False
    return content.startswith('File transfer available at ') and '/webrtcgateway/filetransfer/' in content


def _is_armoured_body(body):
    if not body or not isinstance(body, str):
        return False
    stripped = body.strip()
    return stripped.startswith('-----BEGIN PGP MESSAGE-----') and stripped.endswith('-----END PGP MESSAGE-----')


def _row_details(row, body=True):
    """One stored chat_messages row as a plain dict, for the info panel."""
    fields = ('msgid', 'direction', 'time', 'local_uri', 'remote_uri', 'cpim_from',
              'cpim_to', 'cpim_timestamp', 'content_type', 'status', 'media_type',
              'encryption', 'read', 'uuid', 'journal_id', 'sip_callid',
              'metadata', 'related_msg_id', 'related_action', 'category', 'private',
              'encryption_keys', 'failure_reason')
    result = {}
    for name in fields:
        try:
            result[name] = getattr(row, name)
        except Exception:
            pass
    for name in ('deleted',):
        try:
            result[name] = getattr(row, name)
        except Exception:
            pass
    if body:
        try:
            result['body_length'] = len(row.body or '')
            result['body'] = row.body
        except Exception:
            pass
    return result


class MessageInfo(object):
    def __init__(self, id, content=None, content_type='text/plain', call_id=None, direction='outgoing', sender=None, recipient=None, timestamp=None, status=None, encryption=None, require_delivered_notification=False, require_displayed_notification=False):
    
        self.id = id
        self.call_id = call_id
        self.pjsip_id = None
        # Whether this message is sitting in the sending queue right now.
        # Not the same question as its status: a message waiting for a
        # route is failed_local AND queued, and the heartbeat must be able
        # to tell those apart or it hands the queue a second copy of a
        # message that is already in it.
        self.queued = False
        self.direction = direction
        self.sender = sender       # an identity object with uri and display_name
        self.recipient = recipient # an identity object with uri and display_name
        self.timestamp = timestamp
        self.content = content if isinstance(content, bytes) else content.encode()
        self.content_type = content_type
        self.status = status
        self.encryption = encryption
        self.require_delivered_notification = require_delivered_notification
        self.require_displayed_notification = require_displayed_notification
        # Retry bookkeeping for answers worth trying again (RETRIABLE_SEND_CODES):
        # how many attempts were answered that way, when the next one is due
        # (time.time(), 0 = now), and what the last answer said.
        self.attempts = 0
        self.next_attempt = 0.0
        self.failure_reason = None

    def retry_due(self):
        return time.time() >= (self.next_attempt or 0.0)


def address_of(uri):
    """user@host of a SIPURI or of an address in text form, as strings."""
    if isinstance(uri, str):
        text = uri.strip()
        for scheme in ('sips:', 'sip:'):
            if text.lower().startswith(scheme):
                text = text[len(scheme):]
                break
        return text.split(';', 1)[0].split('?', 1)[0]
    user = uri.user.decode() if isinstance(uri.user, bytes) else uri.user
    host = uri.host.decode() if isinstance(uri.host, bytes) else uri.host
    return '%s@%s' % (user, host)


def same_address(one, other):
    """Whether two addresses are the same one to send to.

    Case does not count, and neither does the domain of a phone number: that
    is the provider the number was dialled through, not another address.
    """
    one, other = address_of(one).lower(), address_of(other).lower()
    if one == other:
        return True
    number, other_number = (text.partition('@')[0].lstrip('+') for text in (one, other))
    return number == other_number and number.isdigit()


class OTRInternalMessage(MessageInfo):
    def __init__(self, content):
        super(OTRInternalMessage, self).__init__('OTR', content=content, content_type='text/plain')


class OTRVerificationHost(object):
    """The shape ChatOtrSmp expects, over a messages conversation.

    That window was written against the MSRP chat controller, which owns a
    session and a stream; a conversation has neither -- it has an address
    and an OTR context. The half-dozen attributes the window actually
    reads are provided here rather than by changing a window the chat
    session still depends on. One object stands in for all three roles it
    reaches through (controller, sessionController, stream), because they
    are three names for the same conversation as far as this window is
    concerned.
    """

    def __init__(self, viewer):
        self._viewer = viewer
        self.sessionController = self
        self.stream = self

    @property
    def titleShort(self):
        return self._viewer.display_name or self._viewer.remote_uri

    @property
    def remoteAOR(self):
        return self._viewer.remote_uri

    @property
    def encryption(self):
        return self._viewer.encryption

    def log_info(self, text):
        self._viewer.log_info(text)

    def revalidateToolbar(self):
        pass

    def updateEncryptionWidgets(self):
        try:
            self._viewer.notification_center.post_notification(
                'ChatStreamOTREncryptionStateChanged', sender=self._viewer)
        except Exception:
            pass


class SMSSplitView(NSSplitView):
    """The divider above the composer, which doubles as a status line.

    Two registers: the quiet one that counts characters, and a loud one
    for a state the user is *in* and has to be able to get out of. Editing
    a message is the second kind -- the composer looks completely ordinary
    while it holds someone else's words, and a grey line in the divider was
    not enough to say so.
    """

    text = None
    emphasized = False
    attributes = NSDictionary.dictionaryWithObjectsAndKeys_(
                            NSFont.systemFontOfSize_(NSFont.labelFontSize()-1), NSFontAttributeName,
                            NSColor.darkGrayColor(), NSForegroundColorAttributeName)

    @objc.python_method
    def _noticeColor(self):
        for name in ('systemOrangeColor', 'orangeColor'):
            try:
                return getattr(NSColor, name)()
            except (AttributeError, TypeError):
                continue
        return NSColor.redColor()

    @objc.python_method
    def noticeAttributes(self):
        return {NSFontAttributeName: NSFont.boldSystemFontOfSize_(NSFont.labelFontSize() + 2),
                NSForegroundColorAttributeName: self._noticeColor()}

    @objc.python_method
    def currentAttributes(self):
        return self.noticeAttributes() if self.emphasized else self.attributes

    def setText_(self, text):
        self.setText_emphasized_(text, False)

    def setText_emphasized_(self, text, emphasized):
        changed = bool(emphasized) != bool(self.emphasized)
        self.text = NSString.stringWithString_(text)
        self.emphasized = bool(emphasized)
        if changed:
            # The divider is taller while it is shouting, so the panes
            # around it have to be given their new sizes.
            self.adjustSubviews()
        self.setNeedsDisplay_(True)

    def dividerThickness(self):
        return NSFont.labelFontSize() + (8 if self.emphasized else 1)

    def drawDividerInRect_(self, rect):
        if self.emphasized:
            # A tinted band, so the notice reads as a state the window is
            # in rather than as one more line of chrome.
            colour = self._noticeColor().colorWithAlphaComponent_(0.18)
            colour.set()
            NSRectFill(rect)
        else:
            NSSplitView.drawDividerInRect_(self, rect)
        if self.text:
            attributes = self.currentAttributes()
            size = self.text.sizeWithAttributes_(attributes)
            point = NSMakePoint(NSMaxX(rect) - size.width - 10,
                                rect.origin.y + (rect.size.height - size.height) / 2.0)
            self.text.drawAtPoint_withAttributes_(point, attributes)


# Distinct reasons a message timestamp could not be read, so the
# report below is made once each rather than once per message.
_timestamp_fallbacks = set()


def _label_time(value):
    """A caption envelope's timestamp as an aware UTC datetime, or None."""
    if not value:
        return None
    try:
        import dateutil.parser
        when = dateutil.parser.isoparse(str(value))
    except (ValueError, TypeError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when.astimezone(datetime.timezone.utc)


# (account, address) pairs whose public key has already been looked up in
# this run of the application. A lookup is a SIP MESSAGE to the server, and
# an address with no key published answers 404 every time it is asked, so
# asking again on each open would put a request on the wire for every click
# and get the same nothing back. Once per launch is enough to pick up a key
# published since the last one; the menu's Lookup Public Key is the way to
# ask again on purpose, and it does not consult this.
_public_key_lookups = set()


# Distinct from None, which is the real answer "this address belongs to no
# contact" and is worth caching just as much as a hit.
_UNRESOLVED = object()

# Rows that belong to another row rather than standing on their own: a live
# location's trail ticks, and the meeting updates that work the same way. The
# share's own row carries the accumulated trail (see storable_envelope), so a
# page does not need these to draw the map -- and a share that ran for an hour
# puts hundreds of them in front of the fifty messages the user asked for.
LOCATION_TICK_ACTIONS = ('location_update', 'meeting_update')


@implementer(IObserver)
class SMSViewController(NSObject):

    chatViewController = objc.IBOutlet()
    splitView = objc.IBOutlet()
    smileyButton = objc.IBOutlet()
    outputContainer = objc.IBOutlet()
    addContactView = objc.IBOutlet()
    addContactLabel = objc.IBOutlet()
    zoom_period_label = ''

    # Name of the nib providing this viewer's content view. The nib is what
    # wires the `chatViewController` outlet, so overriding this alone swaps
    # the whole rendering stack.
    nib_name = "MessageView"

    # MESSAGES per page -- not rows: renderable_cutoff() turns this into a
    # timestamp and the fetch takes whatever rows that span holds, so 50 is
    # 50 bubbles even in a conversation whose recent traffic is mostly
    # sidecars. It was 100 while a page was counted in rows, where a third
    # of them might draw nothing.
    #
    # Kept small on purpose. Opening a conversation is the one moment the user
    # is waiting on this application with nothing to look at, and every message
    # in the page costs a view, an attributed string and a text measurement
    # before the first pixel. Scrolling back is a different bargain: the
    # transcript is already on screen and a short wait for older messages is
    # one the user has asked for.
    showHistoryEntries = 50
    # Unknown until the count comes back, which is deliberately after the
    # first page is drawn. The label says "unknown" for that moment rather
    # than the render waiting for a full table scan.
    total_history_messages = -1
    remoteTypingTimer = None
    # The loading spinner's own state: when it started, why, and the timer
    # that ends it if the history page never comes back. None means the
    # spinner is not running -- the widget itself cannot be asked, and a
    # stop logged against a spinner that was never started says nothing.
    loading_started = None
    loading_reason = None
    loading_watchdog = None
    # How long a page may take before the spinner is called off. Generous,
    # because a busy db thread has been seen to take 90s to answer -- but
    # finite, because a spinner with no end is what a user reads as a hang.
    LOADING_WATCHDOG_SECONDS = 20.0
    handle_scrolling = True
    scrollingTimer = None
    scrolling_back = False
    message_count_from_history = 0

    contact = None
    not_read_queue_started = False
    not_read_queue_paused = False
    incoming_queue_started = False
    started = False
    paused = False

    account = None
    # Whether the local identity of this conversation has been settled.
    # False only for an outgoing conversation with an address nothing is
    # known about yet; see confirmOutgoingAccount.
    account_confirmed = False
    target_uri = None
    routes = None
    
    private_key = None
    public_key = None
    # (address, its public key), replaced as one: messages are encrypted in the
    # sending queue's thread, which must never pair an address with the key of
    # another one while the conversation is being moved.
    peer_key = (None, None)
    my_public_key = None
    # The conversation load trace this viewer reports its phases under, set
    # while the viewer is built. None whenever nothing is being timed.
    trace_key = None
    otr_verification_window = None
    public_key_sent = False
    # one lookup per conversation, and only once the user has said something
    public_key_requested = False

    windowController = None
    last_route = None
    chatOtrSmpWindow = None
    dns_lookup_in_progress = False
    # {path handed to MSRP: transfer id of the bubble it belongs to}. An
    # MSRP transfer reports its end by file path and shares no id with the
    # conversation, so the path is the only handle back to the bubble.
    msrp_transfers = None
    # {transfer id: the last ft_info.status logged for it}. The state
    # machine is reported by four different notifications, several of which
    # fire repeatedly, so the change is what gets a line rather than the
    # notification.
    msrp_transfer_states = None
    # {transfer id: (meta, local copy)} for files written for a neighbour who
    # was not on the network. The counterpart of a pending message: the copy
    # is made and the bubble drawn now, and the transfer itself waits for a
    # route the same way a message does.
    pending_transfers = None
    last_failure_reason = None
    last_route_failure_reason = None
    otr_negotiation_timer = None
    pgp_encrypted = False
    bonjour_lookup_enabled = True
    account_info = None
    oldest_timestamp = None
    # Where the transcript was told to start reading backwards from. None
    # means "the present", which is every conversation until the user picks
    # a date out of the history navigator.
    history_before_date = None
    # Which filter chips the stored conversation holds, read from SQL after
    # each page. None until the first page has landed, and the filter bar
    # falls back to reading the bubbles on screen until then.
    available_categories = None

    @objc.python_method
    def nibName(self):
        """The nib holding this viewer's content view.

        Importing the two modules here registers their classes with the ObjC
        runtime; without that the nib has nothing to instantiate.
        """
        import MessageListView          # noqa: F401 -- customClass in MessageView.xib
        import NativeChatViewController # noqa: F401 -- customClass in MessageView.xib
        return self.nib_name

    @property
    def host(self):
        """The object hosting this viewer's content view.

        Today always an SMSWindowController; once the drawer lands it may also
        be a MessagePaneController. Both implement the host protocol described
        in MessageHost.py. `windowController` remains the storage attribute so
        that existing assignments and call sites keep working unchanged.
        """
        return self.windowController

    @host.setter
    def host(self, value):
        self.windowController = value

    def initWithAccount_target_name_instance_(self, account, target, display_name, instance_id, selected_contact=None, is_replication_message=False, defer_contact=False):
        _t = load_trace_tick()
        self = objc.super(SMSViewController, self).init()
        if self:
            self.keys_path = ApplicationData.get('keys')
            self.messages = {}
            self.sent_readable_messages = set()

            self.session_id = str(uuid.uuid1())
            self.instance_id = instance_id

            self.notification_center = NotificationCenter()
            self.account = account
            self.target_uri = target

            self.encryption = OTREncryption(self)

            # {message id: SIPURI of the other party}, for the messages of a
            # contact with several addresses: what is sent about a message (a
            # receipt, a removal) goes to the address it was exchanged with.
            self.message_peers = {}
            # addresses our public key was sent to
            self.public_key_sent_to = set()
            # {DNSLookup: route cache key it is resolving}
            self.route_lookups = {}

            self.outgoing_queue = EventQueue(self._send_message)   # outgoing messages
            self.incoming_queue = EventQueue(self._receive_message) # displayed messages
            self.not_read_queue = EventQueue(self._send_read_notification) # not_read incoming messsages

            self.history = ChatHistory()
            self.msg_id_list = set() # prevent display of duplicate messages
            self.msrp_transfers = {}
            self.msrp_transfer_states = {}
            self.pending_transfers = {}
            # Tracks the bubble id (the envelope's `sessionId`, plus the
            # meet `role` when a session carries two coordinate tracks) of
            # every location share that has been rendered in this viewer.
            # The presence of an id here means "we already drew that
            # bubble" — trail ticks for it should land via
            # updateLocationMessage instead of spawning a new one.
            self.location_bubble_ids = set()
            # reply id -> the id of the message it answers. Built from the
            # companion metadata messages, which travel on their own and in
            # no guaranteed order relative to the replies they describe.
            self.reply_targets = {}
            # transfer id -> {'peaks': ..., 'spectrum': ...}. A recording's
            # waveform cannot ride in its own envelope (the server relays a
            # fixed field set and drops the rest), so it arrives as its own
            # message, before or after the transfer it belongs to.
            self.audio_metadata = {}
            # transfer id -> {'label', 'timestamp', ...}: the caption set on a
            # picture or a movie with Edit Caption, here or on another
            # device. Its own message, like a waveform, and deliberately not
            # cleared when the transcript reloads: a filtered page brings no
            # sidecars with it, and a caption once seen is still the caption.
            self.media_labels = {}
            # What the last file transfer filed here will be uploaded
            # from: the cache's copy of it, or the original when no copy
            # could be made. Read by a caller that owns a temporary file
            # and has to know whether the transfer is still reading it.
            self.last_transfer_source = None
            # Which road that transfer took: 'web' for an upload to the
            # account's file transfer service, 'msrp' for one offered
            # directly to the other party. The two are not interchangeable
            # to a caller -- only the first leaves a message in the
            # conversation for a companion message to refer to.
            self.last_transfer_route = None
            # Lifecycle breadcrumbs already posted, keyed session:kind, so
            # a signal that arrives twice (live and then again on journal
            # replay, or from two of our devices) writes one note only.
            self.location_notes = set()
            # Sessions whose teardown signal we have already seen, with the
            # footer text it stamped. A stop can arrive before the bubble
            # it refers to (a journal batch is not ordered by session), so
            # the label is kept here and applied when the bubble renders.
            self.location_ended = {}
            # The trail behind each live share, keyed by bubble id and kept
            # oldest-first. A location_update extends it rather than merely
            # moving the pin, which is what lets the bubble draw the path
            # and scrub back through it -- and what gets written into the
            # row, so a reload rebuilds the whole share rather than only
            # its last known position.
            self.location_tracks = {}

            self.local_uri = '%s@%s' % (account.id.username, account.id.domain)
            self.remote_uri = '%s@%s' % (self.target_uri.user.decode(), self.target_uri.host.decode())
            if selected_contact is not None:
                self.contact = selected_contact
            elif self.account is BonjourAccount():
                # NEVER the address book for a neighbour. getContact creates
                # a Contact when the address is unknown, and a link-local
                # address is a machine on a network rather than a person:
                # the entry is saved, filed under Messages, synced to XCAP
                # and comes back on every launch, named after an IP that
                # belonged to somebody for an afternoon. That is where rows
                # like "76324180@192.168.3.50" came from.
                #
                # The Bonjour group already holds the row for this
                # neighbour, keyed by their instance id -- live if they are
                # here, restored from history if not.
                try:
                    self.contact = NSApp.delegate().contactsWindowController.getBonjourContact(
                        self.instance_id, self.remote_uri)
                except Exception as e:
                    self.log_debug('Cannot find the Bonjour contact for %s: %s'
                                   % (self.instance_id, e))
                    self.contact = None
            elif defer_contact:
                # Opened from the search box: an existing contact is used,
                # a missing one is created by ensureContactForOutgoing on
                # the first send, not merely for having looked.
                self.contact = SMSWindowManager.SMSWindowManager().getContact(self.remote_uri, create=False)
            else:
                self.contact = SMSWindowManager.SMSWindowManager().getContact(self.remote_uri, addGroup=True)

            self.display_name = self.contact.name if self.contact else display_name
            
            self.is_replication_message = is_replication_message

            self.trace_key = load_trace_key(self.remote_uri)
            load_trace_bucket('-- viewer init head', _t)
            load_trace_mark(self.trace_key, 'resolve')
            _t = load_trace_tick()

            self.load_remote_public_keys()
            self.load_private_key()
            load_trace_mark(self.trace_key, 'pgp keys')

            try:
                position = NSApp.delegate().contactsWindowController.accounts.index(self.account)
            except ValueError:
                self.account_info = None
            else:
                self.account_info = NSApp.delegate().contactsWindowController.accounts[position]
                if self.account is not BonjourAccount() and self.account.sip.always_use_my_proxy:
                    self.last_route = self.account_info.route

            self.log_info('Using account %s with target %s' % (self.local_uri, self.target_uri))
            self.updatePGPEncryptionState()

            self.notification_center.add_observer(self, name='ChatStreamOTREncryptionStateChanged')
            self.notification_center.add_observer(self, name='BlinkContactsHaveChanged')
            for name in ('BlinkFileTransferDidEnd', 'BlinkFileTransferDidStart',
                         'BlinkFileTransferUpdate', 'BlinkFileTransferProgress'):
                self.notification_center.add_observer(self, name=name)
            self.notification_center.add_observer(self, name='SIPAccountRegistrationDidSucceed', sender=self.account)
            self.notification_center.add_observer(self, name='PGPPublicKeyReceived', sender=self.account)

            load_trace_bucket('-- viewer init body', _t)
            _t = load_trace_tick()
            NSBundle.loadNibNamed_owner_(self.nibName(), self)
            load_trace_mark(self.trace_key, 'nib')
            load_trace_bucket('-- nib load', _t)

            # No DNS on open. A conversation that is only read costs
            # nothing; the route is resolved the moment one is actually
            # needed -- the user starts typing, or something is sent
            # (message, IMDN receipt, is-composing, PGP key).

        return self

    @objc.python_method
    def updatePGPEncryptionState(self):
        """Work out whether this conversation is PGP encrypted, and say so.

        Encrypted here means what sendMessage means by it: PGP on for the
        account, our private key loaded, and the remote party's public key
        in hand. Those three arrive at different times -- the keys are read
        when the viewer is built, and the peer's key often only lands later,
        in answer to a lookup -- so the state has to be recomputed whenever
        one of them changes rather than settled once at startup. Without
        this a key that arrived after the conversation was opened left the
        lock grey over messages that were in fact being encrypted.

        The notification is posted only on a real change: it redraws every
        lock in the application.
        """
        try:
            active = bool(pgp_enabled_for_account(self.account)
                          and self.private_key and self.public_key)
        except Exception as e:
            self.log_info('Cannot determine the PGP state: %s' % str(e))
            return
        if active == self.pgp_encrypted:
            return
        self.pgp_encrypted = active
        if active:
            self.log_info('PGP encryption is available')
        else:
            # Three conditions, and the grey lock used to report only that one
            # of them was false. Which one is the difference between "this
            # account has no key", "the peer's key never arrived" and "PGP is
            # switched off for the account" -- three different things to do.
            missing = []
            if not pgp_enabled_for_account(self.account):
                missing.append('PGP is disabled for account %s' % self.account.id)
            if not self.private_key:
                missing.append('no private key loaded for %s' % self.account.id)
            if not self.public_key:
                missing.append('no public key on file for %s (%s/%s.pubkey)'
                               % (self.remote_uri, self.keys_path, self.remote_uri))
            self.log_info('PGP encryption is not available: %s' % '; '.join(missing))
        self.notification_center.post_notification('PGPEncryptionStateChanged', sender=self)

    @objc.python_method
    def load_remote_public_keys(self, request_if_missing=False):
        """Load the contact's key from disc; ask the server only if told to.

        Creating a viewer must not put anything on the wire. Selecting a
        contact creates one, so an automatic lookup here meant merely
        clicking a name sent a SIP MESSAGE -- and for an address the server
        does not know, came back 404. The lookup now happens when the user
        actually sends something, or on demand from Contacts > Lookup
        Public Key.
        """
        public_key_path = "%s/%s.pubkey" % (self.keys_path, self.remote_uri)

        if not os.path.exists(public_key_path):
            if request_if_missing:
                self.requestPublicKey()
            return

        try:
            key, _ = pgpy.PGPKey.from_file(public_key_path)
        except Exception as e:
            self.log_info('Cannot import PGP public key: %s' % str(e))
            return
        problem = pgp_key_problem(key)
        if problem:
            # Not kept: a key we cannot encrypt to is no key, and keeping
            # it made every send try, fail, and fall through.
            self.log_error('PGP public key of %s in %s cannot be encrypted to (%s); '
                           'messages to %s will not be encrypted'
                           % (self.remote_uri, public_key_path, problem, self.remote_uri))
            self.public_key = None
            self.peer_key = (self.remote_uri, None)
            return
        self.public_key = key
        self.peer_key = (self.remote_uri, key)
        self.log_info('PGP public key of %s imported from %s' % (self.remote_uri, public_key_path))

    @objc.python_method
    def public_key_for(self, uri):
        """The key to encrypt to this address with, or None. Never the key of
        another address of the contact."""
        address, key = self.peer_key
        if address is not None and same_address(uri, address):
            return key
        path = "%s/%s.pubkey" % (self.keys_path, address_of(uri))
        if not os.path.exists(path):
            return None
        try:
            key, _ = pgpy.PGPKey.from_file(path)
            problem = pgp_key_problem(key)
        except Exception as e:
            problem = str(e)
        if problem:
            self.log_error('PGP public key in %s cannot be encrypted to: %s' % (path, problem))
            return None
        return key

    @objc.python_method
    def load_private_key(self):
        if self.account.enabled and (not self.account.sms.private_key or not os.path.exists(self.account.sms.private_key)):
            # Once the addressbook and the server have said whether a key
            # exists, one is generated silently when nothing could carry a key
            # it would orphan, otherwise the user is asked. It is made in a
            # thread; this viewer's load_private_key is called again when done.
            SMSWindowManager.SMSWindowManager().offerKeyGeneration(self.account)

        if not self.account.sms.private_key or not os.path.exists(self.account.sms.private_key):
            # No key available (user declined, account disabled, or deferred) —
            # nothing to load; encrypted messaging stays unavailable for now.
            return

        try:
            self.private_key, _ = pgpy.PGPKey.from_file(self.account.sms.private_key)
        except Exception as e:
            self.log_info('Cannot import PGP private key: %s' % str(e))
        else:
            self.log_info('My PGP private key imported from %s' % self.account.sms.private_key)

        public_key_path = "%s/%s.pubkey" % (self.keys_path, self.account.id)

        try:
            key, _ = pgpy.PGPKey.from_file(public_key_path)
        except Exception as e:
            self.log_info('Cannot import my own PGP public key: %s' % str(e))
            return
        problem = pgp_key_problem(key)
        if problem:
            # Messages still go out encrypted to the other party; only the
            # copy for this account's own devices is lost, and that is said.
            self.log_error('My PGP public key in %s cannot be encrypted to (%s); '
                           'sent messages will not be readable on my other devices'
                           % (public_key_path, problem))
            self.my_public_key = None
            return
        self.my_public_key = key
        self.log_info('My PGP public key imported from %s' % public_key_path)

    @property
    def enableIsComposing(self):
        return self.account.sms.enable_composing

    @property
    def otr_enabled(self):
        return otr_enabled_for_account(self.account)
                
    def dealloc(self):
        if self.remoteTypingTimer:
            self.remoteTypingTimer.invalidate()

        # Targets self, so it holds a retain on a conversation that is
        # going away -- and a live timer at dealloc is how PyObjC ends up
        # releasing a half-dead instance inside CFRunLoop.
        self.cancelLoadingWatchdog()

        # A popover still on screen when the conversation it belongs to
        # goes away is a panel anchored to a view that no longer exists.
        picker = getattr(self, 'smiley_picker', None)
        if picker is not None:
            picker.dispose()
            self.smiley_picker = None

        if self.encryption.active:
            self.stopEncryption()

        self.chatViewController.close()
        objc.super(SMSViewController, self).dealloc()
        
    @objc.python_method
    def heartbeat(self):
        #self.log_info('--- We have a stack of %d messages' % len(self.messages.keys()))

        for message in list(self.messages.values()):
            if message.content_type in (IsComposingDocument.content_type, "text/pgp-public-key", "text/pgp-private-key"):
                if ISOTimestamp.now() - message.timestamp > datetime.timedelta(seconds=30):
                    try:
                        self.messages.pop(message.id)
                    except KeyError:
                        pass

                    continue
            
            # Bookkeeping traffic that never got an answer. Nothing draws it
            # and nothing resends it, so a receipt or an API call that failed
            # locally used to sit here as MSG_STATE_SENDING for the life of
            # the conversation -- and every pass over it raised on the log
            # line below, which ended the tick for this conversation and for
            # every conversation after it.
            if (message.content_type in CONTROL_CONTENT_TYPES
                    or message.content_type == IMDNDocument.content_type):
                if ISOTimestamp.now() - message.timestamp > datetime.timedelta(seconds=60):
                    try:
                        self.messages.pop(message.id)
                    except KeyError:
                        pass

                    continue

            if message.status != MSG_STATE_SENDING:
                self.log_debug('Message %s %s: %s' % (message.id, message.content_type, message.status))
            else:
                self.log_debug('Message %s %s is sent by PJSIP: %s' % (message.content_type, message.id, message.pjsip_id))

            # `not message.queued` is what keeps a resend from becoming
            # several. While there is no route the queue is paused, so a
            # message put on it stays on it -- and its status stays
            # failed_local, which is the very condition tested here. Without
            # the flag this ticked once every ten seconds and each tick
            # added another copy of the same message, all of which went out
            # the moment a route came back.
            if (message.status == MSG_STATE_FAILED_LOCAL and not message.pjsip_id and not message.queued
                    and ISOTimestamp.now() - message.timestamp > datetime.timedelta(seconds=20)
                    and (not hasattr(message, 'retry_due') or message.retry_due())):
                if host.default_ip is not None:
                    if self.account is BonjourAccount():
                        if self.bonjour_lookup_enabled:
                            self.log_info('Resending message %s' % message.id)
                            message.queued = True
                            self.outgoing_queue.put(message)
                    else:
                        self.log_info('Resending message %s' % message.id)
                        message.queued = True
                        self.outgoing_queue.put(message)
                    
                    if not self.routes:
                        self.lookup_destination(self.target_uri)

                else:
                    self.log_debug('Waiting for connectivity to resend message %s' % message.id)
                    continue

            if message.status in (MSG_STATE_DELIVERED, MSG_STATE_FAILED, MSG_STATE_DISPLAYED, MSG_STATE_SENT):
                try:
                    self.messages.pop(message.id)
                except KeyError:
                    pass

        if host.default_ip and (not self.last_route or self.paused):
            self.lookup_destination(self.target_uri)
        elif not host.default_ip and self.last_route:
            self.last_route = None
            self.stop_queue()

    def awakeFromNib(self):
        # setup smiley popup
        self.chatViewController.startRendering()
        self.chatViewController.setAccount_(self.account)
        self.chatViewController.resetRenderedMessages()

        # The smileys are no longer a menu on the nib's popup: they are a
        # grid in a popover, opened from a button that floats inside the
        # composer. The renderer puts that button there and hides the
        # popup; all that is left here is owning the panel, because it
        # lasts as long as the conversation does.
        self.smiley_picker = None

    @objc.python_method
    def revalidateToolbar(self):
        pass

    @objc.python_method
    def isOutputFrameVisible(self):
        return True

    @objc.python_method
    def log_info(self, text):
        BlinkLogger().log_info("[Message with %s] %s" % (self.instance_id or self.remote_uri, text))

    @objc.python_method
    def log_debug(self, text):
        BlinkLogger().log_debug("[Message with %s] %s" % (self.instance_id or self.remote_uri, text))

    @objc.python_method
    def log_error(self, text):
        BlinkLogger().log_error("[Message with %s] %s" % (self.instance_id or self.remote_uri, text))

    @objc.IBAction
    def addContactPanelClicked_(self, sender):
        if sender.tag() == 1:
            NSApp.delegate().contactsWindowController.addContact(uris=[(self.target_uri, 'sip')])

        self.addContactView.removeFromSuperview()
        # Re-stacked rather than stretched to the container: the transcript
        # shares the top of that container with the range label, the search
        # field and the filter chips, and a frame set to the container's full
        # height draws over all three.
        try:
            self.chatViewController.updateHistoryChrome()
        except AttributeError:
            frame = self.chatViewController.outputView.frame()
            frame.origin.y = 0
            frame.size = self.outputContainer.frame().size
            self.chatViewController.outputView.setFrame_(frame)

    # msgid currently being edited, or None. Editing is delete-and-resend,
    # the model Sylk Mobile uses (ChatBox.sendEditedMessage): nothing on the
    # wire supports changing a message in place, so the original is removed
    # for both parties and the new text goes out under a fresh id -- carrying
    # the ORIGINAL timestamp, which is what keeps the edited message where it
    # was in the conversation instead of jumping to the end. No metadata is
    # involved: for text this is purely a delete followed by a send.
    editing_message_id = None
    editing_message_timestamp = None

    @objc.python_method
    def begin_editing_message(self, msgid, text, timestamp=None):
        """Load a sent message back into the composer for editing."""
        input_text = self.chatViewController.inputText
        if input_text is None:
            return
        self.editing_message_id = msgid
        self.editing_message_timestamp = timestamp
        input_text.setString_(text or '')
        input_text.didChangeText()
        window = input_text.window()
        if window is not None:
            window.makeFirstResponder_(input_text)
        # caret at the end, so the user can extend rather than retype
        input_text.setSelectedRange_(NSMakeRange(len(str(input_text.string())), 0))
        self.showEditingHint(True)
        self.log_info('Editing message %s' % msgid)

    # The message the composer is currently answering, and what to show
    # above it while it does. Reply and edit are mutually exclusive states:
    # an edit replaces a message that was already sent, and a reply makes a
    # new one, so entering either leaves the other.
    replying_to_id = None
    replying_to_sender = None
    replying_to_text = None

    @objc.python_method
    def begin_reply_to_message(self, msgid, sender=None, text=None, from_self=False):
        """Aim the composer at a message and show what is being answered."""
        input_text = self.chatViewController.inputText
        if input_text is None or not msgid:
            return
        self.cancel_editing_message()
        self.replying_to_id = str(msgid)
        self.replying_to_sender = sender or ''
        self.replying_to_text = text or ''
        window = input_text.window()
        if window is not None:
            window.makeFirstResponder_(input_text)
        self.showReplyHint(True)
        self.log_info('Replying to message %s' % msgid)

    @objc.python_method
    def cancel_reply(self):
        if self.replying_to_id is None:
            return False
        self.log_info('Reply to %s cancelled' % self.replying_to_id)
        self.replying_to_id = None
        self.replying_to_sender = None
        self.replying_to_text = None
        self.showReplyHint(False)
        return True

    @objc.python_method
    def showReplyHint(self, replying):
        """The original, above the composer, while the answer is typed."""
        try:
            if replying:
                quote = ' '.join((self.replying_to_text or '').split())
                if len(quote) > REPLY_HINT_CHARS:
                    quote = quote[:REPLY_HINT_CHARS].rstrip() + u'\u2026'
                who = self.replying_to_sender or NSLocalizedString("message", "Label")
                self.splitView.setText_emphasized_(
                    NSLocalizedString("\u21a9 Replying to %s: %s \u2014 press Escape to cancel",
                                      "Label") % (who, quote), True)
            else:
                chars_left = MAX_MESSAGE_LENGTH - self.chatViewController.inputText.textStorage().length()
                self.splitView.setText_emphasized_(
                    NSLocalizedString("%i chars left", "Label") % chars_left, False)
        except Exception as e:
            self.log_debug('Cannot show the reply hint: %s' % e)

    @objc.python_method
    def send_reply_link(self, reply_id, original_id, timestamp):
        """Tell the other side that one message answers another.

        A separate message, exactly as Sylk Mobile does it: the link is
        not carried inside the reply, so both ends agree on where to look
        for it. Sent BEFORE the reply so a peer that renders as it
        receives has the link in hand when the reply lands, rather than
        drawing a plain bubble and correcting it a moment later.
        """
        body = reply_envelope(reply_id, original_id, str(uuid.uuid4()),
                              self.remote_uri, timestamp)
        self.sendMessage(body, LEGACY_LOCATION_CONTENT_TYPE)
        self.note_reply_link({'reply_id': str(reply_id),
                              'original_id': str(original_id),
                              'metadata_id': ''}, render=False)

    @objc.python_method
    def cancel_editing_message(self):
        if self.editing_message_id is None:
            return False
        self.log_info('Editing of message %s cancelled' % self.editing_message_id)
        self.editing_message_id = None
        self.editing_message_timestamp = None
        input_text = self.chatViewController.inputText
        if input_text is not None:
            input_text.setString_('')
            input_text.didChangeText()
        self.showEditingHint(False)
        return True

    @objc.python_method
    def showEditingHint(self, editing):
        try:
            if editing:
                self.splitView.setText_emphasized_(NSLocalizedString(
                    "\u270e Editing message \u2014 press Escape to cancel", "Label"), True)
            else:
                chars_left = MAX_MESSAGE_LENGTH - self.chatViewController.inputText.textStorage().length()
                self.splitView.setText_emphasized_(
                    NSLocalizedString("%i chars left", "Label") % chars_left, False)
        except Exception as e:
            self.log_error('Cannot update the editing hint: %s' % e)

    @objc.python_method
    def delete_message(self, id, local=False):
        self.log_info('Delete message %s ' % id)
        self.history.delete_message(id);
        self.chatViewController.markMessage(id, 'deleted')
        try:
            from SMSWindowManager import SMSWindowManager
            # Queued behind the delete on the database thread, so the re-read
            # no longer sees the row: a deleted last message stops being quoted.
            SMSWindowManager().refreshMessagePreview(self.conversation_peer_uri())
        except Exception as e:
            self.log_error('Cannot refresh the conversation preview: %s' % e)
        if local:
            return
        if self.account is BonjourAccount():
            # There is no server to ask. sylk-api-message-remove is a call
            # TO SylkServer, which performs the removal and relays a notice
            # to the other party; sent to a neighbour it is a content type
            # they do not act on, so the message stayed on their screen and
            # in their history while it was gone from ours.
            #
            # So send the notice itself, in the shape the receiving side
            # already understands -- the same JSON the journal and the
            # server relay carry, read by _parseMessageRemoval. Peer to
            # peer, the notice IS the removal; there is no third party to
            # perform it.
            #
            # If they are not on the network it waits with everything else
            # and goes out when they come back, which is right: a removal
            # that arrives late still removes.
            self.sendMessage(json.dumps({'contact': self.local_uri, 'message_id': id}),
                             'application/sylk-message-remove', recipient_uri=self.message_peers.get(id))
        else:
            self.sendMessage(id, 'application/sylk-api-message-remove', recipient_uri=self.message_peers.get(id))

    @objc.python_method
    def messages_read(self):
        for message in self.messages.values():
            if message.content_type not in (IsComposingDocument.content_type, IMDNDocument.content_type):
                self.update_message_status(message.id, MSG_STATE_DISPLAYED)

    @objc.IBAction
    def insertSmiley_(self, sender):
        smiley = sender.representedObject()
        self.chatViewController.appendAttributedString_(smiley)

    @objc.python_method
    def showSmileyPicker(self, button):
        """Open the grid above the composer's smiley key."""
        if getattr(self, 'smiley_picker', None) is None:
            from SmileyPicker import SmileyPicker
            self.smiley_picker = SmileyPicker(self)
        self.smiley_picker.showFromButton(button)

    @objc.python_method
    def insertSmileyText(self, text):
        """Type a picked smiley into the composer.

        Typed, not appended: insertText_ is the same door the keyboard
        comes through, so the smiley lands at the caret rather than at
        the end, takes the composer's own font and colour, joins the undo
        stack, fires the change notification the character counter
        listens for, and passes the length limit ChatInputTextView
        enforces there. Appending a bare attributed string to the text
        storage skips all six -- and an attributed string carrying no
        font attribute is how a smiley gets inserted and shows nothing.

        Plain text, because that is what these are: the transcript
        substitutes the picture when it renders, and an image in the
        composer would send a message nobody else can read.
        """
        input_text = self.chatViewController.inputText
        if input_text is None:
            self.log_error('Cannot insert %s: there is no composer' % text)
            return
        window = input_text.window()
        if window is not None:
            # Focused first: insertText_ goes in at the insertion point,
            # and the picker had the keyboard until a moment ago.
            window.makeFirstResponder_(input_text)
        try:
            input_text.insertText_(text)
        except Exception as e:
            self.log_error('Cannot insert %s: %s' % (text, e))
            return
        self.log_debug('Inserted the smiley %s' % text)

    @objc.python_method
    def confirmOutgoingAccount(self):
        """Settle which account this conversation talks from, once.

        Returns True when the caller may go ahead, False when the user
        cancelled -- in which case nothing at all must be sent, not even
        the key exchange or the typing notice that ordinarily precede a
        message, because each of those is itself a message from a local
        identity the user has not agreed to use.

        Asked at the first outgoing thing the user does rather than when
        the conversation is created: selecting a contact in the list
        creates one, and a panel on every click of the list would be
        unusable. By the time somebody types, the question is real.

        Nothing is asked when there is nothing to choose:

        - one enabled SIP account, so the answer is already on screen;
        - a Bonjour conversation, which is addressed by instance id on
          the link local account and cannot run on any other;
        - an address this application has already talked to, either way:
          that conversation has an account, and starting over on a
          different one would answer from an address the peer never
          wrote to;
        - one of our own addresses, where the account that owns it is
          the only one holding its keys;
        - an address on a domain one of our accounts is on, which names
          that account: the recipient is a full SIP address by the time a
          conversation exists, so there is nothing to guess and nothing
          the user could usefully be asked.
        """
        if self.account_confirmed:
            return True

        if self.account is BonjourAccount() or self.instance_id is not None:
            self.account_confirmed = True
            return True

        # A transcript with something in it is not a new contact, whatever
        # the account map says. It is asked here as well because that map
        # is seeded from history on a green thread at startup, and a reply
        # typed in the first seconds of a launch would otherwise be asked
        # about a conversation plainly already on screen.
        if self.total_history_messages > 0 or self.message_count_from_history > 0:
            self.account_confirmed = True
            return True

        import MessageAccountPicker
        accounts = MessageAccountPicker.messaging_accounts()
        if len(accounts) < 2:
            self.account_confirmed = True
            return True

        manager = SMSWindowManager.SMSWindowManager()

        try:
            remembered = manager.accountForRemoteURI(self.remote_uri)
        except Exception as e:
            self.log_error('Cannot tell which account %s uses: %s' % (self.remote_uri, e))
            remembered = None
        if remembered is not None:
            # Known conversation. The account it already runs on wins, and
            # the header pill remains the way to move it.
            self.account_confirmed = True
            return True

        try:
            own = NSApp.delegate().contactsWindowController.accountForOwnURI(self.remote_uri)
        except Exception as e:
            self.log_error('Cannot tell whether %s is one of our accounts: %s'
                           % (self.remote_uri, e))
            own = None
        if own is not None:
            self.account_confirmed = True
            return True

        # The domain settles it whenever we are on that domain ourselves.
        # Sending to alice@example.com from an account somewhere else would
        # reach her from an address her server has no reason to accept, so
        # there is no choice here to put to the user -- only a move to make,
        # if the conversation was created on whatever the toolbar happened
        # to be showing.
        try:
            local = MessageAccountPicker.account_for_domain(self.remote_uri, accounts)
        except Exception as e:
            self.log_error('Cannot tell whether %s is on one of our domains: %s'
                           % (self.remote_uri, e))
            local = None
        if local is not None:
            if local is not self.account:
                self.log_info('%s is on our own domain, talking from %s'
                              % (self.remote_uri, local.id))
                self.setAccount(local)
            try:
                manager.noteMessageAccount(self.account, self.remote_uri)
            except Exception as e:
                self.log_error('Cannot record the account of %s: %s' % (self.remote_uri, e))
            self.account_confirmed = True
            return True

        try:
            chosen = MessageAccountPicker.pick_account(self.remote_uri, self.display_name,
                                                       preselected=self.account)
        except Exception as e:
            # A panel that cannot be shown must not be a conversation that
            # cannot be had. The account stays whatever it already was --
            # which is the behaviour this asks about, not a worse one --
            # and it is not asked again for this conversation.
            self.log_error('Cannot ask which account to send to %s from: %s'
                           % (self.remote_uri, e))
            self.account_confirmed = True
            return True

        if chosen is None:
            return False

        if chosen is not self.account:
            self.setAccount(chosen)

        # Remembered here rather than after the send: the user has decided
        # which identity this conversation has, and a message that fails
        # to go out does not undecide it.
        try:
            manager.noteMessageAccount(self.account, self.remote_uri)
        except Exception as e:
            self.log_error('Cannot record the account for %s: %s' % (self.remote_uri, e))

        self.account_confirmed = True
        self.log_info('Conversation with %s will be sent from %s'
                      % (self.remote_uri, self.local_uri))
        return True

    @objc.python_method
    def setAccount(self, account):
        """Send from a different local account from this point on.

        History is keyed by the remote party rather than by the pair, so
        the transcript stays exactly where it is; what changes is the
        identity the NEXT message goes out with, and everything that hangs
        off it -- the route, the keys, the per-account settings. Messages
        already sent keep the account they were sent from: this is a
        change to what happens next, not a rewrite of what happened.

        Returns True when the conversation actually moved.
        """
        if account is None or account is self.account:
            return False
        if self.account is BonjourAccount() or account is BonjourAccount():
            # A Bonjour conversation is addressed by instance id on a link
            # local account. Moving it onto a SIP account (or the reverse)
            # would not be the same conversation with the same person, so
            # it is refused rather than half-done.
            self.log_info('Cannot move a Bonjour conversation to another account')
            return False

        previous = self.account

        # An OTR session was negotiated between two AORs. Carrying it over
        # would leave the peer decrypting for an identity we no longer send
        # from, so it ends here, visibly, rather than breaking quietly.
        if self.encryption.active:
            self.log_info('Stopping OTR: the conversation with %s is moving to account %s'
                          % (self.remote_uri, account.id))
            self.stopEncryption()

        for name in ('SIPAccountRegistrationDidSucceed', 'PGPPublicKeyReceived'):
            try:
                self.notification_center.remove_observer(self, name=name, sender=previous)
            except Exception:
                pass

        self.account = account
        self.local_uri = '%s@%s' % (account.id.username, account.id.domain)

        for name in ('SIPAccountRegistrationDidSucceed', 'PGPPublicKeyReceived'):
            self.notification_center.add_observer(self, name=name, sender=account)

        # The route was resolved for the old account's proxy and registrar,
        # and a message sent over it would go out with the wrong identity
        # on it. Dropped rather than re-resolved: the next thing that needs
        # a route looks one up, and nothing needs one yet.
        self.routes = None
        self.last_route = None
        self.last_route_failure_reason = None
        self.dns_lookup_in_progress = False

        try:
            position = NSApp.delegate().contactsWindowController.accounts.index(account)
        except ValueError:
            self.account_info = None
        else:
            self.account_info = NSApp.delegate().contactsWindowController.accounts[position]
            if account.sip.always_use_my_proxy:
                self.last_route = self.account_info.route

        # My PGP key is the new account's, and whether the conversation can
        # be encrypted is a question about that key, not the old one's.
        self.private_key = None
        self.load_private_key()
        self.pgp_encrypted = bool(account.sms.private_key and self.public_key)
        self.notification_center.post_notification('PGPEncryptionStateChanged', sender=self)

        try:
            self.chatViewController.setAccount_(account)
            self.chatViewController.showSystemMessage(
                NSLocalizedString("Messages are now sent from %s", "System message") % self.local_uri,
                ISOTimestamp.now())
        except Exception as e:
            self.log_error('Cannot note the account change in the transcript: %s' % e)

        self.log_info('Messages to %s are now sent from %s' % (self.remote_uri, self.local_uri))
        # The header names the account, and it is not always the user who
        # changed it: a message arriving on another account moves the
        # conversation too.
        self.notification_center.post_notification(
            'BlinkConversationAccountChanged', sender=self,
            data=NotificationData(account=account))
        return True

    @objc.python_method
    def setTarget(self, target):
        """Continue on another address of the same contact from here on.

        The counterpart of setAccount for the other party. The transcript is
        the contact's and stays. Messages already queued keep the address they
        were written to (see _destination_of).

        Returns True when the conversation actually moved.
        """
        if target is None or self.account is BonjourAccount() or self.instance_id is not None:
            return False
        if isinstance(target, str):
            try:
                target = SIPURI.parse(str('sip:%s' % address_of(target)))
            except Exception as e:
                self.log_error('Cannot send messages to %s: %s' % (target, e))
                return False
        if not target.user or same_address(target, self.target_uri) or self.isConferenceRoom():
            return False

        previous = self.remote_uri
        # negotiated with the previous address
        if self.encryption.active:
            self.log_info('Stopping OTR: the conversation with %s is moving to %s'
                          % (previous, address_of(target)))
            self.stopEncryption()

        try:
            old_route = self.route_cache_key(self.target_uri)
            new_route = self.route_cache_key(target)
        except Exception:
            old_route, new_route = None, True

        if self.public_key_sent:
            self.public_key_sent_to.add(address_of(previous).lower())

        # The key goes first and is dropped, not just reloaded: with no key on
        # file for the new address the old one would stay in use.
        self.peer_key = (None, None)
        self.public_key = None
        self.target_uri = target
        self.remote_uri = address_of(target)
        self.__dict__.pop('_matching_contact', None)
        self.public_key_sent = self.remote_uri.lower() in self.public_key_sent_to
        self.public_key_requested = False
        self.load_remote_public_keys()

        if old_route != new_route:
            self.routes = None
            self.last_route = None
            self.last_route_failure_reason = None
            self.dns_lookup_in_progress = False

        self.log_info('Messages for %s are now sent to %s' % (previous, self.remote_uri))
        self.updatePGPEncryptionState()
        self.notification_center.post_notification(
            'BlinkConversationTargetChanged', sender=self,
            data=NotificationData(uri=self.remote_uri, previous_uri=previous))
        self.requestPublicKeyIfMissing()
        return True

    @objc.python_method
    def _peer_uri(self, address):
        """The SIPURI to send to for the address a message was exchanged with;
        the conversation's own when it is the same one or cannot be used."""
        if not address or self.account is BonjourAccount() or self.instance_id is not None:
            return self.target_uri
        try:
            if same_address(address, self.target_uri):
                return self.target_uri
            uri = SIPURI.parse(str('sip:%s' % address_of(address)))
            return uri if uri.user else self.target_uri
        except Exception:
            return self.target_uri

    @objc.python_method
    def _destination_of(self, message):
        """Where a queued message goes: the address it was written to, which
        is not always the one the conversation has moved to since."""
        if self.account is BonjourAccount() or message.recipient is None:
            return self.target_uri          # a neighbour's address changes, the neighbour does not
        return message.recipient.uri

    @objc.python_method
    def _route_to(self, destination):
        """The route for an address, or None when it is not resolved yet."""
        key = self.route_cache_key(destination)
        if key == self.route_cache_key(self.target_uri):
            return self.last_route
        routes = SMSWindowManager.SMSWindowManager().cachedRoutes(key)
        return routes[0] if routes else None

    @objc.python_method
    @run_in_green_thread
    def _resolve_and_requeue(self, message, destination):
        """Find the route of a message for an address the conversation has left,
        then put the message back on the queue."""
        try:
            key = self.route_cache_key(destination)
            uri, tls_name = self.lookup_inputs(destination)
            routes = DNSLookup().lookup_sip_proxy(uri, SIPSimpleSettings().sip.transport_list, tls_name=tls_name).wait()
            if not routes:
                raise DNSLookupError('no routes found')
        except Exception as e:
            self.log_info('No route to %s for message %s: %s' % (address_of(destination), message.id, e))
            message.queued = False
            if self.is_renderable(message):
                message.status = MSG_STATE_FAILED_LOCAL
                message.pjsip_id = None
                self.messages[message.id] = message         # the heartbeat tries again
                self.update_message_status(message.id, MSG_STATE_FAILED_LOCAL)
            return
        SMSWindowManager.SMSWindowManager().storeRoutes(key, routes)
        message.queued = True
        self.outgoing_queue.put(message)

    @objc.python_method
    def matchesTargetOrInstanceAndAccount(self, target, instance_id, account,
                                          target_contact=_UNRESOLVED):
        """Is this the conversation for `target` on `account`?

        Ordered cheapest-first, and that ordering is the point. This is asked
        of EVERY open viewer every time a conversation is opened, and it used
        to begin by resolving two addresses through the address book -- two
        scans of every contact in every group, per viewer, before looking at
        an instance id or an account that would have answered on its own. The
        cost was quadratic in (conversations open x contacts) and it showed:
        411 ms to open a conversation late in a session, against 70 ms early.

        `target_contact` lets the caller resolve the target once for the whole
        sweep instead of once per viewer; the viewer's own contact is cached
        and dropped when the address book changes.
        """
        if instance_id is not None and instance_id == self.instance_id:
            return True

        # Required by every remaining branch, and free.
        if self.account != account:
            return False

        if self.target_uri == target:
            return True

        # Only now is the address book worth asking: two conversations with
        # different addresses can still be the same person.
        if target_contact is _UNRESOLVED:
            target_contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(target)
        if not target_contact:
            return False
        this_contact = self.matchingContact()
        return bool(this_contact) and this_contact == target_contact

    @objc.python_method
    def matchingContact(self):
        """This conversation's address book contact, resolved once.

        Cached because resolving it walks every contact in every group, and
        nothing about this viewer's address changes for its lifetime. Dropped
        when the address book changes, which is what keeps a contact edited
        into (or out of) this conversation from being missed.
        """
        contact = self.__dict__.get('_matching_contact', _UNRESOLVED)
        if contact is _UNRESOLVED:
            contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(self.target_uri)
            self._matching_contact = contact
        return contact

    @objc.python_method
    def gotMessage(self, sender_identity, id, call_id, direction, content, content_type, is_replication_message=False, window=None,  cpim_imdn_events=None, imdn_timestamp=None, account=None, imdn_message_id=None, from_journal=False, status=None, metadata=None, counts_as_unread=False, peer_uri=None):
        # peer_uri: the other party's address this message was exchanged with,
        # when the contact has several and it may not be the conversation's.

        self.is_replication_message = is_replication_message

        if id in self.msg_id_list:
            self.log_debug('Discard duplicate message %s' % id)
            return

        if id in self.sent_readable_messages:
            self.log_info('Discard message %s that looped back to myself' % id)
            return

        message_tuple = (sender_identity, id, call_id, direction, content, content_type, is_replication_message, window, cpim_imdn_events, imdn_timestamp, account, imdn_message_id, status, metadata, counts_as_unread, peer_uri)

        self.incoming_queue.put(message_tuple)

    @objc.python_method
    def _storeCompanionRow(self, sender_identity, msgid, call_id, direction, content,
                           content_type, imdn_timestamp, status, peer_uri=None):
        """Write a sylk-message-metadata row (reply link, waveform, caption)."""
        try:
            try:
                timestamp = ISOTimestamp(imdn_timestamp)
            except (DateParserError, TypeError, ValueError):
                timestamp = ISOTimestamp.now()
            if direction == 'outgoing':
                recipient = ChatIdentity(self.target_uri, self.display_name)
            else:
                recipient = ChatIdentity(self.account.uri, self.account.display_name)
            info = MessageInfo(msgid, call_id=call_id, direction=direction,
                               sender=sender_identity, recipient=recipient,
                               timestamp=timestamp, content=content,
                               content_type=str(content_type),
                               status=status or ('delivered' if direction == 'incoming' else 'sent'),
                               encryption='')
            # Not a message: it must not move the conversation up the list.
            self.add_to_history(info, stamps_conversation_time=False, peer_uri=peer_uri)
        except Exception as e:
            self.log_error('Cannot store %s %s: %s' % (content_type, msgid, e))

    @objc.python_method
    def _storeEncryptedRow(self, message_tuple, ciphertext, timestamp):
        """Store a PGP message as it came, before decrypting it. Returns its row id, or None.

        Unread on the same terms as the row stored once it is decrypted, so a
        message that never opens still shows in the badge after a restart.
        """
        (sender_identity, id, call_id, direction, content, content_type, is_replication_message, window, cpim_imdn_events, imdn_timestamp, account, imdn_message_id, status, metadata, counts_as_unread, peer_uri) = message_tuple
        msg_id = imdn_message_id if imdn_message_id and is_replication_message else id
        try:
            from SMSWindowManager import SMSWindowManager
            on_screen = SMSWindowManager()._conversationIsOnScreen(self.account, self.remote_uri)
            unread = (counts_as_unread and direction == 'incoming' and not is_replication_message
                      and not on_screen and (status or MSG_STATE_DELIVERED) != 'displayed')
            recipient = ChatIdentity(self._peer_uri(peer_uri), self.display_name) if direction == 'outgoing' else ChatIdentity(self.account.uri, self.account.display_name)
            cpim_to = format_identity_to_string(recipient, format='full')
            cpim_from = format_identity_to_string(sender_identity, format='full') if sender_identity else ''
            self.history.add_message(msg_id, 'sms', self.local_uri, self.filed_under(peer_uri), direction, cpim_from, cpim_to,
                                     str(timestamp), ciphertext, str(content_type), "0", status or MSG_STATE_DELIVERED,
                                     call_id=call_id, encryption='', read=0 if unread else 1)
        except Exception as e:
            self.log_error('Cannot store encrypted message %s: %s' % (msg_id, e))
            return None
        return msg_id

    @objc.python_method
    def _receive_message(self, message_tuple):
        (sender_identity, id, call_id, direction, content, content_type, is_replication_message, window, cpim_imdn_events, imdn_timestamp, account, imdn_message_id, status, metadata, counts_as_unread, peer_uri) = message_tuple

        if content_type in ('text/pgp-public-key', 'text/pgp-private-key'):
            return

        if peer_uri:
            self.message_peers[imdn_message_id if imdn_message_id and is_replication_message else id] = self._peer_uri(peer_uri)

        # Two content types that never take the text path, for opposite
        # reasons: application/sylk-location-sharing carries coordinate
        # ticks and lifecycle signals with an envelope and encryption
        # rules of their own, so it gets a dedicated renderer;
        # application/sylk-message-metadata carries nothing that is
        # rendered at all.
        if content_type == LEGACY_LOCATION_CONTENT_TYPE:
            # The companion pipeline, and nothing else. Every flavour of
            # it is a note ABOUT another message -- a reply link, a
            # recording's waveform, a consumed mark, the note saying which
            # conversation a call recording belongs in. None becomes a
            # bubble, none asks for a receipt, and none raises a banner.
            # Location travelled here once and has had a content type of
            # its own for a long time; a flavour this build does not know
            # is still not a location, so it is taken in silently rather
            # than announced as one.
            #
            # Stored first, whatever it turns out to be. With the
            # conversation open this is the ONLY road the row takes to SQL
            # -- the manager persists companion rows itself only when no
            # viewer exists -- and a link applied to the screen alone is
            # gone on the next reload, turning the reply back into an
            # unrelated remark. A journal entry the manager already stored
            # lands on the duplicate path of add_message and is left as is.
            self._storeCompanionRow(sender_identity, id, call_id, direction, content,
                                    content_type, imdn_timestamp, status, peer_uri=peer_uri)
            link = reply_metadata(content)
            if link is not None:
                self.note_reply_link(link, timestamp=imdn_timestamp)
                return
            recording = peaks_metadata(content)
            if recording is not None:
                self.note_audio_metadata(recording)
                return
            caption = label_metadata(content)
            if caption is not None:
                self.note_media_label(caption)
            return

        if content_type == LOCATION_CONTENT_TYPE:
            self._receive_location_message(message_tuple)
            return

        icon = NSApp.delegate().contactsWindowController.iconPathForURI(format_identity_to_string(sender_identity))

        sender_name = format_identity_to_string(sender_identity, format='compact')
        if direction == 'incoming':
            sender_name = self.normalizeSender(sender_name)

        try:
            timestamp = ISOTimestamp(imdn_timestamp)
        except (DateParserError, TypeError, ValueError) as e:
            # Falling back to now() silently is how a whole replayed
            # conversation ends up stamped with the moment of the sync --
            # and, through add_to_history -> noteMessageTime, how every
            # row in the contact list ends up showing the same time.
            # Reported once per distinct reason so it stays out of the
            # way on a big journal but can never be silent again.
            reason = '%s:%r' % (type(e).__name__, imdn_timestamp)
            if reason not in _timestamp_fallbacks:
                _timestamp_fallbacks.add(reason)
                self.log_error('Cannot read the timestamp %r on message %s (%s); '
                               'falling back to the current time'
                               % (imdn_timestamp, id, e))
            timestamp = ISOTimestamp.now()
            timestamp_is_fabricated = True
        else:
            timestamp_is_fabricated = False

        try:
            require_delivered_notification = imdn_timestamp and cpim_imdn_events and 'positive-delivery' in cpim_imdn_events and direction == 'incoming' and content_type != IMDNDocument.content_type
            require_displayed_notification = imdn_timestamp and cpim_imdn_events and 'display' in cpim_imdn_events and direction == 'incoming' and content_type != IMDNDocument.content_type
            if (require_delivered_notification or require_displayed_notification) and not self._receiptAllowed(timestamp):
                # older than this device's first sync minus its recent days: an archive, never confirmed from here
                require_delivered_notification = require_displayed_notification = False
            
            is_html = content_type == 'text/html'
            encrypted = False
            call_cdr = None
            
            text_content = content.decode().strip()

            if content_type == CALL_CONTENT_TYPE:
                # A call replicated from another device, or from the server.
                # The record travels in the metadata side band; the body is a
                # plain-text cache of the same thing, and the line drawn is
                # synthesized from the record either way.
                call_cdr = call_record(text_content, metadata)
                summary = call_summary(call_cdr, this_device_id())
                if summary is None:
                    self.log_debug('Discarding call %s: unreadable record' % id)
                    return
                content = summary.encode()
                text_content = summary
                is_html = False

            pgp_row_id = None
            if text_content.startswith('-----BEGIN PGP MESSAGE-----') and text_content.endswith('-----END PGP MESSAGE-----'):
                # Stored first, as it came, before anything can go wrong with
                # it: a message that does not decrypt (no key yet, a key it was
                # not sealed to, a bug) keeps its ciphertext row, which the
                # background decryptor opens once a key can. The plaintext
                # replaces the ciphertext below when it opens here.
                pgp_row_id = self._storeEncryptedRow(message_tuple, text_content, timestamp)
                from MessageHost import private_key_for_message, load_private_keys
                if not self.private_key and not load_private_keys():
                    self.chatViewController.showSystemMessage("No PGP private key available", ISOTimestamp.now(), is_error=True)
                    return
                else:
                    try:
                        # Sealed to whichever of our accounts it was addressed
                        # to, which is not always the one this conversation is
                        # on: replicated history and a peer writing to another
                        # of our addresses both arrive here.
                        pgpMessage = pgpy.PGPMessage.from_blob(text_content)
                        private_key = private_key_for_message(pgpMessage, self.private_key)
                        if private_key is None:
                            raise pgpy.errors.PGPError('no private key on this device opens it')
                        decrypted_message = private_key.decrypt(pgpMessage)
                    except (pgpy.errors.PGPDecryptionError, pgpy.errors.PGPError) as e:
                        if self.pgp_encrypted:
                            self.pgp_encrypted = False
                            self.notification_center.post_notification('PGPEncryptionStateChanged', sender=self)
                        #self.chatViewController.showSystemMessage("PGP decryption error: %s" % str(e), ISOTimestamp.now(), is_error=True)

                        self.chatViewController.showMessage(call_id, id, direction, sender_name, icon, "PGP decryption error: %s" % str(e), timestamp, state=MSG_STATE_FAILED, media_type='sms')

                        self.log_error('PGP decrypt error: %s' % str(e))
                        if pgp_row_id is not None:
                            self.history.store_undecryptable_message(pgp_row_id, str(e))
                        if require_delivered_notification:
                            self.sendIMDNNotification(id, 'failed')
                        return
                    else:
                        self.log_debug('PGP message %s decrypted' % id)
                        if not self.pgp_encrypted:
                            self.pgp_encrypted = True
                            self.notification_center.post_notification('PGPEncryptionStateChanged', sender=self)

                        content = pgp_plaintext_bytes(decrypted_message)
                        if content is None:
                            self.log_error('Decrypted PGP message %s carried no payload' % id)
                            return
            else:
                self.pgp_encrypted = False
            
            if content_type not in (IsComposingDocument.content_type, IMDNDocument.content_type) and not is_replication_message:
                self.sendMyPublicKey()

                try:
                    content = self.encryption.otr_session.handle_input(content, content_type)
                except IgnoreMessage:
                    self.log_info('OTR message %s received' % call_id)
                    return None
                except UnencryptedMessage:
                    self.log_info('OTR in use but unencrypted message received')
                    encrypted = False
                    encryption_active = True
                except EncryptedMessageError as e:
                    self.log_info('OTP encrypted message error: %s' % str(e))
                    return None
                except OTRFinishedError:
                    self.chatViewController.showSystemMessage("Recipient ended OTR encryption", ISOTimestamp.now(), is_error=True)
                    self.log_info('OTR has finished')
                    encrypted = False
                    encryption_active = False
                except OTRError as e:
                    self.log_info('OTP error: %s' % str(e))
                    return None
                else:
                    #self.log_info('OTR message %s handled without error' % call_id)
                    encrypted = encryption_active = self.encryption.active

            if isinstance(content, bytes):
                try:
                    content = content.decode('utf-8')
                except UnicodeDecodeError:
                    # shown with replacement characters rather than lost without a trace
                    self.log_error('Message %s is not valid UTF-8, shown with replacement characters' % call_id)
                    content = content.decode('utf-8', errors='replace')

            if is_file_transfer_notice(content_type, content):
                self.log_info('Dropped file transfer notice %s: the transfer comes as its own message' % call_id)
                if pgp_row_id is not None:
                    self.history.delete_message(pgp_row_id)     # its ciphertext was stored before it could be read
                return None

            if pgp_row_id is not None and self.pgp_encrypted:
                # the row stored with the ciphertext gets the plaintext (storing it
                # again below only updates the state of an existing row)
                self.history.update_decrypted_message(pgp_row_id, content)

            if is_otr_wire_text(content):
                if content.lstrip().startswith('?OTR:'):
                    # Ciphertext that the session did not take. Either it is a
                    # blob from another of my own devices -- whose session I do
                    # not hold and never will -- or the peer is talking OTR at a
                    # session that has gone away on this side.
                    if not is_replication_message:
                        self.log_info('Dropped %s OTR message that could not be decoded' % content_type)
                        self.chatViewController.showSystemMessage("Recipient ended OTR encryption", ISOTimestamp.now(), is_error=True)

                        if self.encryption.active:
                            self.stopEncryption()
                    else:
                        self.chatViewController.showSystemMessage("OTR encrypted message from another device of my own", ISOTimestamp.now())
                else:
                    # Handshake traffic: the version query, the tagged-plaintext
                    # notice, a protocol error, a fragment. It is addressed to
                    # the OTR implementation, not to a reader -- showing it as a
                    # bubble is showing the user a wire dump.
                    self.log_info('Dropped OTR protocol traffic (%s)' % content.lstrip()[:16])

                return None

            msg_id = imdn_message_id if imdn_message_id and is_replication_message else id

            if msg_id in self.msg_id_list:
                return

            self.msg_id_list.add(msg_id)

            status = status or MSG_STATE_DELIVERED

            if require_delivered_notification:
                self.sendIMDNNotification(id, 'delivered')

            # "Is the user actually looking at THIS conversation", not "is
            # our window the key one". With the messages pane there is one
            # window holding every conversation, so isKeyWindow was true
            # whenever the main window was in front -- including while the
            # user was reading somebody else entirely, or had the pane
            # closed -- and a message arriving in any other conversation
            # raised no banner at all. It is the ordinary case for a Bonjour
            # neighbour, whose conversation tends to be open already from an
            # earlier exchange. _conversationIsOnScreen asks the host which
            # conversation it is showing; it is also what the journal banner
            # uses, so the two cannot disagree about what counts as read.
            from SMSWindowManager import SMSWindowManager
            on_screen = SMSWindowManager()._conversationIsOnScreen(self.account, self.remote_uri)
            if not is_replication_message and not on_screen and status != 'displayed':
                # Not the raw body. A file transfer arrives as an envelope
                # -- Sylk JSON, or GSMA RCS FT-HTTP XML -- and the bubble
                # renders it into a line about the file; a banner posting
                # the content verbatim shows the user the XML instead.
                # _notificationBody is that rendering, shared with the
                # no-conversation-open path, and it handles HTML, PGP
                # ciphertext and location envelopes on the same grounds.
                nc_body = SMSWindowManager()._notificationBody(content, content_type)
                if nc_body is None:
                    # A content type that cannot be announced at all --
                    # the companion metadata pipeline. Not a banner with
                    # an empty line: no banner.
                    pass
                else:
                    # The conversation key, not the address: it is what the
                    # click opens the conversation by, and for a Bonjour
                    # neighbour the address is a link-local one that will be
                    # somebody else's next week.
                    nc_uri = self.conversation_peer_uri()
                    nc_title, nc_icon = SMSWindowManager().notificationIdentity(
                        nc_uri, self.peer_display_name())
                    NSApp.delegate().notify_new_message(nc_title, nc_body, None,
                                                        uri=nc_uri, icon=nc_icon,
                                                        timestamp=timestamp)

            if encrypted:
                encryption = 'verified' if self.encryption.verified or self.pgp_encrypted else 'unverified'
            elif self.pgp_encrypted:
                encryption = 'verified'
            else:
                encryption = ''

            if call_cdr is not None:
                self.chatViewController.showCallMessage(call_id, msg_id, direction, sender_name,
                                                        icon, call_cdr, timestamp,
                                                        state=status, encryption=encryption)
            else:
                self.chatViewController.showMessage(call_id, msg_id, direction, sender_name, icon, content, timestamp, is_html=is_html, state=status, media_type='sms', encryption=encryption)

            self.notification_center.post_notification('ChatViewControllerDidDisplayMessage', sender=self, data=NotificationData(id=msg_id, direction=direction, history_entry=False, status=status, is_replication_message=is_replication_message, remote_party=format_identity_to_string(sender_identity), local_party=format_identity_to_string(self.account) if self.account is not BonjourAccount() else 'bonjour@local', check_contact=True))

            # save to history
            recipient = ChatIdentity(self._peer_uri(peer_uri), self.display_name) if direction == 'outgoing' else ChatIdentity(self.account.uri, self.account.display_name)
            
            if direction == 'outgoing' and not sender_identity.display_name:
                try:
                    sender_identity.display_name = self.account.display_name
                except AttributeError:
                    # this happens for replicated messages where we have FrozenIdentityHeader received from network
                    pass

            mInfo = MessageInfo(msg_id, call_id=call_id, direction=direction, sender=sender_identity, recipient=recipient, timestamp=timestamp, content=content, content_type=content_type, status=status, encryption=encryption, require_displayed_notification=require_displayed_notification, require_delivered_notification=require_delivered_notification)
            
            # A message whose own timestamp could not be read must not
            # move the conversation to the top of the list: the stamp it
            # would carry there is the time of THIS run, not of the
            # message, and doing that for a whole replayed journal is
            # what makes every row show one identical time.
            # Unread in the table on the same terms the badge was bumped:
            # the manager counted it (noteNewMessageForSession_) because the
            # conversation was not in front of the user. Stored as read, the
            # badge was right for this run and gone after a restart, since
            # the counters are rebuilt from read = 0 rows. Opening the
            # conversation marks the rows read again (_clearUnread).
            unread = (counts_as_unread and direction == 'incoming'
                      and not is_replication_message and not on_screen
                      and status != 'displayed')
            self.add_to_history(mInfo, stamps_conversation_time=not timestamp_is_fabricated,
                                unread=unread, peer_uri=peer_uri)

            if require_displayed_notification:
                self.not_read_queue.put(msg_id)

        except Exception as e:
            self.log_info('Error in render_message: %s' % str(e))
            self.log_info(message_tuple)
            import traceback
            self.log_info(traceback.format_exc())

    @objc.python_method
    def _decrypt_location_blob(self, blob):
        """Decrypt a PGP-armoured location body.

        The key is the one the blob was sealed to -- this conversation's
        account for a live share, another of ours for a trail replayed from
        history that was recorded before the conversation moved account.

        Returns the plaintext, or None when there is no key or the blob
        was encrypted to a key we don't hold. In v2 the blob is the
        coordinates alone; in the legacy metadata format it is the whole
        envelope.
        """
        from MessageHost import private_key_for_message, load_private_keys
        if not self.private_key and not load_private_keys():
            self.log_debug('Cannot decrypt location payload: no PGP private key available')
            return None
        try:
            pgpMessage = pgpy.PGPMessage.from_blob(blob)
            private_key = private_key_for_message(pgpMessage, self.private_key)
            if private_key is None:
                raise pgpy.errors.PGPError('no private key on this device opens it')
            decrypted_message = private_key.decrypt(pgpMessage)
        except (pgpy.errors.PGPDecryptionError, pgpy.errors.PGPError) as e:
            self.log_debug('Cannot decrypt location payload: %s' % str(e))
            return None
        plaintext = pgp_plaintext(decrypted_message)
        if plaintext is None:
            self.log_debug('Decrypted location payload was empty')
        return plaintext

    @objc.python_method
    def _location_payload(self, content, metadata=None, content_type=LOCATION_CONTENT_TYPE):
        """Decode a location message into the payload the renderer needs.

        One entry point for all three wire shapes — v2 (envelope in the
        metadata side-band, content = the armoured coordinates or the
        empty string), v1 (envelope in the JSON body, ciphertext under
        ``value``) and the legacy metadata tick — so everything below
        this line sees a single shape and never learns a version exists.
        """
        try:
            return location_payload(content, metadata,
                                    decrypt=self._decrypt_location_blob,
                                    content_type=content_type)
        except Exception as e:
            self.log_debug('Failed to decode location payload: %s' % str(e))
            return None

    # -- sending a location ------------------------------------------------

    @objc.python_method
    def send_location_once(self, coords):
        """Put "here is where I am" on the wire and draw it. Returns the id.

        The map bubble is drawn from our own copy rather than waiting for
        the message to come back: SylkServer replicates an outgoing
        message to this account's OTHER devices, not to the one that sent
        it, so nothing would ever arrive to draw.
        """
        if not getattr(NSApp.delegate(), 'location_sharing_enabled', True):
            self.log_info('Location sharing is disabled in this build; not sent')
            return None
        if not self.confirmOutgoingAccount():
            return None
        msgid = str(uuid.uuid4())
        body = one_shot_envelope(coords, msgid, now=datetime.datetime.now())
        if body is None:
            self.log_error('Cannot share a location without coordinates: %r' % (coords,))
            self.chatViewController.showSystemMessage(
                NSLocalizedString("Could not read this Mac's location", "Label"),
                ISOTimestamp.now(), is_error=True)
            return None
        self.log_info('Sharing current location as %s' % msgid)
        self.sendMessage(body, LOCATION_CONTENT_TYPE)
        self._render_own_location(msgid, body)
        return msgid

    @objc.python_method
    def send_location_request(self):
        """Ask the other side to share theirs. Returns the request id.

        `messageId` doubles as the request key: sylk-mobile answers with a
        one-shot carrying `requestId` pointing back at it, which is how a
        reply is matched to the ask that prompted it.
        """
        if not self.confirmOutgoingAccount():
            return None
        msgid = str(uuid.uuid4())
        body = location_request_envelope(msgid, now=datetime.datetime.now())
        self.log_info('Requesting the location of %s as %s' % (self.remote_uri, msgid))
        self.sendMessage(body, LOCATION_CONTENT_TYPE)
        self._render_own_location(msgid, body)
        return msgid

    @objc.python_method
    def _render_own_location(self, msgid, body):
        """Draw a location message we just sent, as if it had arrived.

        Through gotMessage rather than straight into the renderer, so it
        goes onto the same queue -- and therefore the same thread -- that
        every other message is drawn from. `direction` is what makes it
        read as ours: the breadcrumb becomes "Location requested" rather
        than "someone asked for your location", and the bubble sits on
        this side of the transcript.
        """
        self.gotMessage(self.account, msgid, msgid, 'outgoing', body,
                        LOCATION_CONTENT_TYPE, account=self.account,
                        imdn_timestamp=ISOTimestamp.now(), status=MSG_STATE_SENT)

    @objc.python_method
    def _receive_location_message(self, message_tuple):
        """Render an incoming location message.

        A share is one chat bubble — the coordinate origin — that every
        subsequent trail tick moves in place, keyed by the envelope's
        ``sessionId`` (plus the meet ``role``, since a meet session
        carries two coordinate tracks and this bubble draws one pin).

        Strategy:
          * ORIGIN tick — render a fresh bubble keyed by the session and
            persist a row under that same id, so a restart finds it.
          * TRAIL tick — move the existing bubble via
            updateLocationMessage and rewrite the persisted row's body to
            the latest position, so the last known point survives a
            restart.
          * TRAIL tick for a bubble we never drew (we missed the origin —
            a fresh install, or a journal-sync race) — bootstrap the
            bubble from this tick so later updates can land on it.
          * COORDINATE-FREE SIGNAL — no bubble: post the lifecycle
            breadcrumb, stamp the session's bubble as ended, and persist
            the signal row so the breadcrumb survives a reload.

        Note a v2 signal legitimately has an **empty content** — the
        whole message is its metadata. That is not a malformed message,
        and it must never be treated as one.
        """
        (sender_identity, id, call_id, direction, content, content_type,
         is_replication_message, window, cpim_imdn_events, imdn_timestamp,
         account, imdn_message_id, status, metadata, counts_as_unread, peer_uri) = message_tuple

        payload = self._location_payload(content, metadata, content_type)
        if payload is None:
            # Either another metadata flavour (rotation / consumed /
            # label / reply / caregiver / …), which Sylk Mobile uses for
            # internal state transitions and Blink doesn't act on, or a
            # coordinate tick we cannot decrypt. Nothing to render and
            # nothing worth persisting. If a later Blink build wants to
            # handle one of those actions, this is the place to add it.
            self.log_debug('Discarding non-renderable %s message %s' % (content_type, id))
            return

        try:
            timestamp = ISOTimestamp(imdn_timestamp)
        except (DateParserError, TypeError):
            timestamp = ISOTimestamp.now()

        sender_name = format_identity_to_string(sender_identity, format='compact')
        if direction == 'incoming':
            sender_name = self.normalizeSender(sender_name)
        icon = NSApp.delegate().contactsWindowController.iconPathForURI(format_identity_to_string(sender_identity))
        status_label = status or MSG_STATE_DELIVERED

        # The breadcrumb goes in before the map so a share's "started
        # sharing" note sorts above its own first bubble.
        self._post_location_note(payload, id, direction, sender_name, timestamp)

        if payload['is_signal']:
            self._stamp_location_ended(payload, id)
            self._persist_location_message(id, call_id, direction, sender_identity,
                                           timestamp, payload, content_type, status_label,
                                           peer_uri=peer_uri)
            return

        bubble_id = location_bubble_id(payload, id)
        self._log_location_grouping(payload, id, bubble_id)

        if bubble_id in self.location_bubble_ids:
            if not payload['is_update']:
                # An origin we have already drawn (retransmit, or a
                # journal-sync race with the live path) — ignore. Trail
                # ticks for it will continue to land in place.
                return
            track = self.location_tracks.setdefault(bubble_id, [])
            append_track_point(track, payload['coords'])
            self.chatViewController.updateLocationMessage(
                bubble_id, payload['coords']['latitude'], payload['coords']['longitude'],
                payload['coords']['accuracy'], payload['coords']['destination'],
                timestamp=payload['coords'].get('timestamp'),
            )
            # Rewrite the origin row's body so a chat reload sees the whole
            # trail, not just the latest position. The merge is what keeps
            # it whole: the same tick is also written by the replication
            # and journal paths, neither of which carries a trail, and a
            # plain overwrite from either of them flattened this one.
            # update_message_body is decorated with @run_in_db_thread so it
            # returns immediately.
            self.history.update_message_body(bubble_id, storable_envelope(payload, track),
                                             merge=merge_location_bodies)
            return

        # Origin tick, or a trail tick whose origin we missed: draw the
        # bubble now so everything after it lands in place.
        self.location_bubble_ids.add(bubble_id)
        self.msg_id_list.add(bubble_id)

        track = self.location_tracks.setdefault(bubble_id, [])
        append_track_point(track, payload['coords'])

        self.chatViewController.showLocationMessage(
            call_id, bubble_id, direction, sender_name, icon,
            payload['coords']['latitude'], payload['coords']['longitude'],
            payload['coords']['accuracy'], payload['coords']['maps_url'], timestamp,
            state=status_label, destination=payload['coords']['destination'],
            status_text=self.location_ended.get(bubble_id),
            track=list(track),
            point_timestamp=payload['coords'].get('timestamp'),
        )
        self.notification_center.post_notification(
            'ChatViewControllerDidDisplayMessage', sender=self,
            data=NotificationData(
                id=bubble_id, direction=direction, history_entry=False,
                status=status_label, is_replication_message=is_replication_message,
                remote_party=format_identity_to_string(sender_identity),
                local_party=format_identity_to_string(self.account) if self.account is not BonjourAccount() else 'bonjour@local',
                check_contact=True,
            ),
        )
        self._persist_location_message(bubble_id, call_id, direction, sender_identity,
                                       timestamp, payload, content_type, status_label,
                                       track=track)

    @objc.python_method
    def _location_note_key(self, payload, msgid):
        return '%s:%s:%s' % (payload.get('session_id') or msgid,
                             payload.get('action'), payload.get('reason') or '')

    @objc.python_method
    @run_in_green_thread
    def fetch_quote_source(self, msgid, callback):
        """Look up one message so a quote can name it, off the GUI thread.

        get_messages goes through block_on, which parks the calling
        thread until the database thread answers -- fine on a green
        thread, a stall of the whole interface on the GUI one. The
        renderer shows a placeholder and this replaces it.
        """
        row = None
        try:
            rows = self.history.get_messages(msgid=str(msgid), count=1)
            row = rows[0] if rows else None
        except Exception as e:
            self.log_error('Cannot read message %s for a quote: %s' % (msgid, e))
        digest = None
        if row is not None:
            digest = {'direction': row.direction,
                      'body': row.body,
                      'content_type': row.content_type,
                      'cpim_from': row.cpim_from}
        self._deliver_quote_source(callback, str(msgid), digest)

    @objc.python_method
    @run_in_green_thread
    def fetch_message_details(self, msgid, callback):
        """Everything stored about one message, for the info panel.

        Off the GUI thread for the same reason as fetch_quote_source.
        """
        msgid = str(msgid)
        details = {'rows': [], 'replies': [], 'related': [], 'error': None}
        try:
            rows, replies, related = self.history.message_details(msgid)
            details['rows'] = [_row_details(row) for row in rows]
            links = []
            for row in replies:
                link = reply_metadata(row.body)
                if link is not None and link.get('original_id') == msgid:
                    links.append({'reply_id': link['reply_id'],
                                  'direction': row.direction,
                                  'time': row.time})
            details['replies'] = links
            details['related'] = [_row_details(row, body=False) for row in related]
        except Exception as e:
            details['error'] = str(e)
            self.log_error('Cannot read the details of message %s: %s' % (msgid, e))

        info = self.messages.get(msgid)
        if info is not None:
            details['live'] = {'status': info.status,
                               'queued': getattr(info, 'queued', None),
                               'encryption': info.encryption,
                               'content_type': info.content_type,
                               'call_id': info.call_id,
                               'pjsip_id': getattr(info, 'pjsip_id', None),
                               'attempts': getattr(info, 'attempts', 0),
                               'next_attempt': (getattr(info, 'next_attempt', 0.0)
                                                if info.status == MSG_STATE_FAILED_LOCAL else 0.0),
                               'failure_reason': getattr(info, 'failure_reason', None)}
        details['reply_to'] = self.reply_targets.get(msgid)
        details['replies_live'] = sorted(reply for reply, original in self.reply_targets.items()
                                         if original == msgid)
        details['local_uri'] = getattr(self, 'local_uri', None)
        details['remote_uri'] = str(getattr(self, 'remote_uri', '') or '')
        self._deliver_quote_source(callback, msgid, details)

    @objc.python_method
    @run_in_gui_thread
    def _deliver_quote_source(self, callback, msgid, row):
        try:
            callback(msgid, row)
        except Exception as e:
            self.log_error('Quote lookup callback failed for %s: %s' % (msgid, e))

    @objc.python_method
    def note_audio_metadata(self, recording, render=True):
        """Record a recording's waveform, and show it if its bubble is up.

        Arrives on its own message and in no fixed order relative to the
        transfer: sent just after the upload on a live exchange, replayed
        in storage order on a catch-up. Both are ordinary.
        """
        transfer_id = recording['transfer_id']
        known = self.audio_metadata.get(transfer_id)
        if known == recording:
            return False
        self.audio_metadata[transfer_id] = recording
        if render:
            try:
                self.chatViewController.applyAudioMetadata(transfer_id, recording)
            except AttributeError:
                pass                    # no player on this renderer
        return True

    @objc.python_method
    def audio_metadata_for(self, transfer_id):
        """The waveform recorded for a transfer, or None."""
        return self.audio_metadata.get(str(transfer_id or ''))

    @objc.python_method
    @run_in_green_thread
    def look_for_audio_metadata(self, transfer_id):
        """Say whether a waveform for this transfer is in the database.

        "The sender has it and the desktop does not" has two very
        different causes and they need telling apart: the message never
        arrived, or it arrived and was discarded before it could be
        stored. Every version of Blink before this one dropped
        action='peaks' at three separate points -- all of them understood
        only location payloads -- so for any recording received before
        then there is genuinely nothing in chat_messages to find, and no
        amount of looking at the bubble will show it.
        """
        transfer_id = str(transfer_id or '')
        if not transfer_id:
            return
        try:
            rows = self.history.get_messages(search_text=transfer_id, count=20)
        except Exception as e:
            self.log_error('Cannot look for the waveform of %s: %s' % (transfer_id, e))
            return
        stored = [row for row in rows
                  if row.content_type == LEGACY_LOCATION_CONTENT_TYPE
                  and peaks_metadata(row.body) is not None]
        if stored:
            self.log_info('A stored waveform for transfer %s exists but was not '
                          'applied -- %d row(s)' % (transfer_id, len(stored)))
            for row in stored:
                recording = peaks_metadata(row.body)
                if recording is not None:
                    self.note_audio_metadata(recording)
        else:
            self.log_info('No waveform stored for transfer %s. Its metadata message '
                          'either never arrived or was received by a build that '
                          'discarded it; the server still has it, so a journal '
                          'resync would bring it back.' % transfer_id)

    @objc.python_method
    def note_media_label(self, caption, render=True):
        """Record the caption of a picture or a movie, and show it.

        Last writer wins by the envelope's own timestamp, not by arrival:
        a journal catch-up and a scroll back both replay older edits after
        newer ones. An envelope whose time cannot be read only fills a gap.
        """
        transfer_id = caption['transfer_id']
        known = self.media_labels.get(transfer_id)
        if known is not None:
            if known.get('label') == caption['label']:
                return False
            new_time = _label_time(caption.get('timestamp'))
            old_time = _label_time(known.get('timestamp'))
            if new_time is None or (old_time is not None and new_time < old_time):
                return False
        self.media_labels[transfer_id] = caption
        self.log_debug('Caption of transfer %s: %r' % (transfer_id, caption['label']))
        if render:
            try:
                self.chatViewController.applyMediaLabel(transfer_id, caption['label'])
            except AttributeError:
                pass                    # no captions on this renderer
        return True

    @objc.python_method
    def media_label_for(self, transfer_id):
        """The caption set on a transfer, or None."""
        caption = self.media_labels.get(str(transfer_id or ''))
        return (caption or {}).get('label') or None

    @objc.python_method
    def send_media_label(self, transfer_id, label):
        """Set the caption of a picture or a movie, here and on the other side.

        Sent the way Sylk Mobile sends it -- a label envelope keyed on the
        transfer id -- so a caption edited on either client shows on both.
        """
        transfer_id = str(transfer_id or '')
        if not transfer_id:
            return None
        label = (label or '').strip()
        timestamp = ISOTimestamp.now()
        body = label_envelope(transfer_id, str(uuid.uuid4()), label,
                              self.remote_uri, timestamp)
        self.log_info('Caption of transfer %s %s' % (transfer_id,
                      'set' if label else 'cleared'))
        msgid = self.sendMessage(body, LEGACY_LOCATION_CONTENT_TYPE)
        self.note_media_label({'transfer_id': transfer_id,
                               'label': label,
                               'timestamp': str(timestamp),
                               'metadata_id': ''})
        return msgid

    @objc.python_method
    def note_reply_link(self, link, timestamp=None, render=True):
        """Record that one message answers another, and show it if we can.

        The link and the reply are two separate messages, so this is
        called both when the link arrives after its reply (the common
        case: the bubble is already on screen and gains a quote) and when
        it arrives first (mobile sends the link first, so on a live
        exchange this is the usual order -- nothing to update yet, and the
        bubble picks the quote up as it is built).
        """
        reply_id = link['reply_id']
        original_id = link['original_id']
        if self.reply_targets.get(reply_id) == original_id:
            return False
        self.reply_targets[reply_id] = original_id
        self.log_info('[replytrace] Message %s is a reply to %s (render=%s)' % (reply_id, original_id, render))
        if render:
            if hasattr(self.chatViewController, 'applyReplyLink'):
                try:
                    self.chatViewController.applyReplyLink(reply_id, original_id)
                except Exception as e:
                    self.log_error('Cannot show the quote on %s: %r' % (reply_id, e))
        return True

    @objc.python_method
    def reply_target_for(self, msgid):
        """The id this message answers, or None."""
        return self.reply_targets.get(msgid)

    @objc.python_method
    def _log_location_grouping(self, payload, msgid, bubble_id):
        """Say which session a coordinate tick was filed under, and why.

        Every tick of one share carries the same `sessionId`, and that id
        is the bubble -- draw two bubbles and one share appears to have
        happened twice, in two places, which is what a split looks like
        from the outside. When the envelope carries no session at all we
        fall back to the tick's own message id, which invents a session
        per tick; that is correct for a one-shot and a bug for anything
        else, and it used to happen in complete silence.
        """
        source = payload.get('session_source') or 'none'
        action = payload.get('action')
        if source in ('sessionId', 'metadataId'):
            self.log_debug('Location %s filed under session %s (from %s)'
                           % (action, bubble_id, source))
            return
        if payload.get('one_shot'):
            return                      # no trail to group; the fallback is right
        if source == 'messageId':
            self.log_info('Location %s %s grouped by messageId, not sessionId -- '
                          'an older sender, or a v2 envelope that did not arrive'
                          % (action, msgid))
            return
        try:
            keys = ','.join(sorted(payload.get('envelope') or {})) or '(empty)'
        except Exception:
            keys = '(unreadable)'
        self.log_error('Location %s %s carries NO session id: filed under its own '
                       'message id, so it will not group with the rest of its '
                       'share. Envelope keys: %s' % (action, msgid, keys))

    @objc.python_method
    def _post_location_note(self, payload, msgid, direction, sender_name, timestamp, before=False):
        """Post a lifecycle breadcrumb for this tick, once per session event.

        The same signal can reach us twice — live and then again when the
        journal replays it, or from two of our own devices — so notes are
        deduped per session:action:reason. Replayed notes are stamped
        with the journalled message's timestamp, not "now", so a device
        draining an old journal slots its breadcrumbs into their correct
        chronological place.
        """
        note = system_note(payload, sender_name, direction)
        if not note:
            return
        key = self._location_note_key(payload, msgid)
        if key in self.location_notes:
            return
        self.location_notes.add(key)
        # A coordinate-free signal is stored as a row of its own under its
        # own id (_persist_location_message), so its note is that message
        # and can be deleted. A note announcing a share is not: the share's
        # row is the map bubble.
        if payload.get('is_signal'):
            self.chatViewController.showSystemMessage(note, timestamp, before=before,
                                                      msgid=msgid, direction=direction)
        else:
            self.chatViewController.showSystemMessage(note, timestamp, before=before)

    @objc.python_method
    def _stamp_location_ended(self, payload, msgid):
        """Mark a session's bubble(s) as finished.

        A teardown carries no role, so it ends both legs of a meet. The
        label is remembered even when no bubble is on screen yet: a
        journal batch is not ordered by session, so the stop can arrive
        before the origin it refers to.
        """
        label = ended_label(payload)
        if not label:
            return
        for bubble in session_bubble_ids(payload, msgid):
            self.location_ended[bubble] = label
            if bubble in self.location_bubble_ids:
                self.chatViewController.setLocationMessageStatus(bubble, label)

    @objc.python_method
    def _persist_location_message(self, msgid, call_id, direction, sender_identity,
                                  timestamp, payload, content_type, status_label,
                                  track=None, peer_uri=None):
        """Insert a chat_messages row for a location message.

        ``msgid`` is the row's primary key — for a coordinate tick that
        is the bubble's stable session id, so trail ticks can later
        rewrite the same row via history.update_message_body; for a
        lifecycle signal it is the message's own id, since the signal is
        a breadcrumb in the timeline rather than the map itself.

        The stored body is the v1-shaped envelope with the coordinates
        decrypted in place, which is what the replay path expects (see
        storable_envelope).
        """
        recipient = ChatIdentity(self._peer_uri(peer_uri), self.display_name) if direction == 'outgoing' else ChatIdentity(self.account.uri, self.account.display_name)
        if direction == 'outgoing' and not sender_identity.display_name:
            try:
                sender_identity.display_name = self.account.display_name
            except AttributeError:
                pass
        mInfo = MessageInfo(
            msgid, call_id=call_id, direction=direction, sender=sender_identity,
            recipient=recipient, timestamp=timestamp,
            content=storable_envelope(payload, track),
            content_type=content_type, status=status_label, encryption='',
        )
        self.add_to_history(mInfo, peer_uri=peer_uri)

    @objc.python_method
    def _send_read_notification(self, id):
        if id is None:
            return

        self.log_info('Send read notification for message %s' % id)
        self.sendIMDNNotification(id, 'displayed')

    def remoteBecameIdle_(self, timer):
        self.publishComposing(False, timer.userInfo())

        if self.remoteTypingTimer:
            self.remoteTypingTimer.invalidate()
        self.remoteTypingTimer = None

    @objc.python_method
    def gotIsComposing(self, window, state, refresh, last_active):
        flag = state == "active"
        if flag:
            if refresh is None:
                refresh = 120

            if last_active is not None and (last_active - ISOTimestamp.now() > datetime.timedelta(seconds=refresh)):
                # message is old, discard it
                return

            if self.remoteTypingTimer:
                # if we don't get any indications in the request refresh, then we assume remote to be idle
                self.remoteTypingTimer.setFireDate_(NSDate.dateWithTimeIntervalSinceNow_(refresh))
            else:
                self.remoteTypingTimer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(refresh, self, "remoteBecameIdle:", window, False)
        else:
            if self.remoteTypingTimer:
                self.remoteTypingTimer.invalidate()
                self.remoteTypingTimer = None

        self.publishComposing(flag, window)

    @objc.python_method
    def publishComposing(self, flag, window):
        """Publish the remote's typing state to everything that draws it.

        The manager first and unconditionally: it keys the state by URI and
        the contact row reads it from there, so a conversation the user has
        not opened -- which has no host at all -- still shows that someone
        is typing at it. The host, when there is one, draws it in the
        conversation header on top of that.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            # The conversation key, not the address: the contact row reads
            # the state by the key it carries, and a Bonjour row carries
            # the neighbour's instance id.
            SMSWindowManager().noteComposing(self.conversation_peer_uri(), flag)
        except Exception as e:
            self.log_error('Cannot note the typing state of %s: %s' % (self.remote_uri, e))

        if window is None:
            # A host may have arrived since the caller captured one -- the
            # idle timer holds whatever was there when the typing started,
            # which is None for a conversation opened part way through.
            try:
                from SMSWindowManager import SMSWindowManager
                window = SMSWindowManager().windowForViewer(self)
            except Exception:
                window = None
        if window is None:
            return
        try:
            window.noteView_isComposing_(self, flag)
        except Exception as e:
            self.log_error('Cannot show the typing state of %s: %s' % (self.remote_uri, e))

    @objc.python_method
    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification.sender, notification.data)

    @objc.python_method
    def inject_otr_message(self, data):
        messageObject = OTRInternalMessage(data)
        self.sendMessage(messageObject)

    @objc.python_method
    def _NH_PGPPublicKeyReceived(self, stream, data):
        if address_of(data.uri).lower() != self.remote_uri.lower():
            return

        self.log_info("Public PGP key for %s was updated" % self.remote_uri)
        self.load_remote_public_keys()
        # The key that just landed may be the one that makes this
        # conversation encrypted; the lock has to hear about it.
        self.updatePGPEncryptionState()

    @objc.python_method
    def _NH_BlinkContactsHaveChanged(self, sender, data):
        # Posted for every change to the address book, not only a neighbour
        # arriving, so this asks whether ours is actually reachable rather
        # than assuming the change was about them. Turning the flag on
        # blindly meant a failed lookup -- and the retry storm behind it --
        # on every unrelated contact change.
        if self.account is BonjourAccount():
            if not self.bonjour_lookup_enabled and self.bonjourNeighbourIsOnline():
                self.log_info('Bonjour neighbour %s is back' % self.instance_id)
                self.bonjour_lookup_enabled = True
                # Resolve now rather than waiting for the next heartbeat.
                # setRoutesResolved calls resend_pending, so whatever was
                # written while they were away goes out as they reappear
                # instead of up to ten seconds later.
                self.lookup_destination(self.target_uri)
        else:
            self.bonjour_lookup_enabled = True
        # The address book moved under us: whichever contact this
        # conversation resolves to has to be worked out again.
        self.__dict__.pop('_matching_contact', None)

    @objc.python_method
    def _NH_SIPAccountRegistrationDidSucceed(self, sender, data):
        if self.account is not BonjourAccount() and self.account.sip.always_use_my_proxy:
            self.last_route = data.registrar
        
            
    @objc.python_method
    def _NH_ChatStreamOTREncryptionStateChanged(self, stream, data):
        try:
            if data.new_state is OTRState.Encrypted:
                local_fingerprint = stream.encryption.key_fingerprint
                remote_fingerprint = stream.encryption.peer_fingerprint
                self.log_info("Chat encryption activated using OTR protocol")
                self.log_info("OTR local fingerprint %s" % local_fingerprint)
                self.log_info("OTR remote fingerprint %s" % remote_fingerprint)
                self.chatViewController.showSystemMessage("OTR encryption enabled", ISOTimestamp.now())
            elif data.new_state is OTRState.Finished:
                self.log_info("OTR encryption has finished")
                self.chatViewController.showSystemMessage("OTR encryption has finished", ISOTimestamp.now(), is_error=True)
            elif data.new_state is OTRState.Plaintext:
                self.log_info("OTR encryption has been deactivated")
                self.chatViewController.showSystemMessage("OTR encryption has been deactivated", ISOTimestamp.now(), is_error=True)
        except:
            import traceback
            traceback.print_exc()

    @objc.python_method
    def update_message_status(self, id, status, direction='outgoing', failure_reason=None):
        self.log_info("Message %s is %s%s" % (id, status,
                                             ': %s' % failure_reason if failure_reason else ''))
        self.history.update_message_status(id, status, failure_reason=failure_reason)
        if direction == 'outgoing':
            self.chatViewController.markMessage(id, status)

    # -- outgoing file transfers -------------------------------------------
    #
    # HTTP upload, not MSRP. The POST *is* the send: SylkServer takes the
    # sender, receiver, transfer id and filename out of the URL, stores the
    # file and emits the application/sylk-file-transfer message itself --
    # to the peer, and back to us through the journal. Sylk Mobile works
    # exactly this way and deliberately never puts a file transfer on the
    # wire as a SIP message; doing both would deliver the file twice.

    @objc.python_method
    def canSendFiles(self):
        """True when this conversation has a way to send a file at all.

        Two roads, and only one of them needs a server: an upload to the
        account's file transfer service, or an MSRP transfer offered
        straight to the other party. An account with nowhere to upload to
        -- a Bonjour neighbour, a plain SIP proxy -- still has the second,
        so answering "no" on a missing upload URL greyed out the paperclip
        for exactly the conversations where MSRP is the only road there is.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            if SMSWindowManager().fileTransferBaseURL(self.account):
                return True
        except Exception:
            pass
        return self.canSendFilesOverMSRP()

    @objc.python_method
    def canSendFilesOverMSRP(self):
        """Whether a file can be offered to the other party over MSRP.

        Needs somewhere to offer it to and a build that carries file
        transfer streams; the other end being online is not knowable from
        here, and an MSRP transfer that nobody answers at least fails in
        front of the user.
        """
        if self.target_uri is None:
            return False
        try:
            return bool(NSApp.delegate().contactsWindowController
                        .sessionControllersManager
                        .isMediaTypeSupported('file-transfer'))
        except Exception:
            return False

    @objc.python_method
    def isConferenceRoom(self):
        try:
            return NSApp.delegate().contactsWindowController.isConferenceAddress(
                getattr(self, 'remote_uri', None), self.account)
        except Exception:
            return False

    @objc.python_method
    def sendFiles(self, paths):
        """Send one or more files, in the order they were given."""
        if self.isConferenceRoom():
            self.log_info('Not sending files to conference room %s from the message pane' % getattr(self, 'remote_uri', None))
            return 0
        if paths and not self.confirmOutgoingAccount():
            return 0
        sent = 0
        for path in paths:
            if self.sendFile(path):
                sent += 1
        return sent

    @objc.python_method
    def sendFilesWithCaption(self, paths, caption):
        """Send files, captioning the single picture or movie among them.

        The caption typed in the attachment preview. It cannot ride in the
        transfer's envelope -- the server relays a fixed field set -- so it
        goes the way Edit Caption sends it, as a label keyed on the id the
        transfer was just given.
        """
        caption = (caption or '').strip()
        if not caption or len(paths or []) != 1:
            return self.sendFiles(paths)
        if not self.confirmOutgoingAccount():
            return 0
        transfer_id = self.sendFile(paths[0])
        if not transfer_id:
            return 0
        try:
            self.send_media_label(transfer_id, caption)
        except Exception as e:
            self.log_error('Cannot send the caption of %s: %s' % (transfer_id, e))
        return 1

    @objc.python_method
    def sendCallRecording(self, path, duration=None, peaks=None):
        """File a recording of a call as a transfer to this account.

        The recording is not the other party's to receive -- they were on
        the call -- so it is addressed to this account, and the server
        emits it to our own devices and to nobody else. That is the whole
        difference from sendFile: the POST is the send, and SylkServer
        takes the receiver out of the URL.

        From us, to us -- both ends. The server refuses an upload that
        claims to come from anybody but the account whose token authorises
        it, so the message it writes names us twice and, filed by its
        addresses, would open a conversation with ourselves: the one place
        nobody would look for the recording of a call with someone else.
        Where it belongs is not in this envelope at all -- the server
        rebuilds the one it broadcasts and keeps none of our fields. It
        travels as its own encrypted note, sent from here immediately
        afterwards: see _sendCallRecordingNote.

        The bubble here is ours all the same, drawn outgoing from the
        moment the file is on disc -- it is our recording, and waiting for
        the round trip to draw it would make it look lost.

        `call_recording` on the envelope is what makes it read as a
        recording rather than as a stray audio file: Sylk Mobile stamps
        the same key, and Blink's own classifier already believes it over
        the mime type.
        """
        # This is for accounts that speak SylkServer's API and no others.
        # Two conditions, and neither is a formality:
        #
        # The upload service, because sendFile's fallback for an account
        # without one is to offer the file to the other party over MSRP --
        # the one thing a call recording must never do. Checked here as
        # well as by the caller for that reason.
        #
        # The API token, because the upload endpoint takes the same
        # credential the journal does and answers 403 without it. An
        # account that has never been issued one does not speak this API,
        # and a POST that is going to be refused would put a red "could
        # not send" line in a conversation about a file the user never
        # asked to send.
        from SMSWindowManager import SMSWindowManager
        if not SMSWindowManager().fileTransferBaseURL(self.account):
            self.log_info('%s has no file transfer service: filing the recording '
                          'on this device only' % self.account.id)
            return self.fileCallRecordingLocally(path, duration=duration, peaks=peaks)
        if not self._apiToken():
            self.log_info('%s holds no API token yet: filing the recording '
                          'on this device only' % self.account.id)
            return self.fileCallRecordingLocally(path, duration=duration, peaks=peaks)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        self.log_info('Sharing the recording %s (%s bytes) with this account'
                      % (os.path.basename(str(path)), size))
        # A neutral name. It says the file is a recording, which is what
        # a filename is for, and nothing about whose call it was or even
        # that it was a call -- the name goes to the server, into its
        # logs, and into the file list of every device. What kind of
        # recording it is travels in the companion metadata, encrypted;
        # see call_recording_envelope.
        #
        # The keys below stay in OUR envelope, which never leaves this
        # device: the upload sends bytes, and the message the server
        # broadcasts is one it writes itself.
        stamp = int(time.time() * 1000)
        extension = os.path.splitext(str(path))[1] or '.wav'
        # The note BEFORE the upload, not after it.
        #
        # Both travel to our other devices, and the transfer's broadcast is
        # gated on the upload finishing while the note is a few hundred
        # bytes on the message queue -- so sending the note first is what
        # makes it arrive first, and a device that has it in hand files the
        # recording in the right conversation on arrival instead of
        # dropping it into the notes-to-self chat and moving it a moment
        # later. The id exists before either of them: it is ours to choose,
        # and nothing but this ordering depends on choosing it here.
        from FileTransferCache import new_transfer_id
        transfer_id = new_transfer_id()
        self._sendCallRecordingNote(transfer_id, duration)
        self._sendCallRecordingPeaks(transfer_id, peaks)
        return self.sendFile(path, duration=duration,
                             receiver=str(self.account.id),
                             transfer_id=transfer_id,
                             filename='audio-recording-%d%s' % (stamp, extension),
                             extra={'call_recording': True})

    @objc.python_method
    def fileCallRecordingLocally(self, path, duration=None, peaks=None, kind='audio'):
        """Put a recording in the conversation without sending it anywhere.

        The road for an account that cannot upload: a PSTN gateway, a plain
        SIP proxy, an account whose token has not been issued yet. A call
        through one of those was recorded, the file was written, and the
        conversation showed a call bubble and nothing else -- the recording
        existed only as a path in the log, which is indistinguishable from
        the feature not working.

        Nothing is sent. Not to the other party, who was on the call and is
        not a recipient of it, and not to our own devices, because there is
        no service here to carry it. This is the local half of
        sendCallRecording and only the local half: the same envelope, the
        same cache copy, the same bubble.

        No `url`, deliberately -- nothing was uploaded, so the copy in the
        transfer cache IS the file, and that is what the renderer reaches for
        first anyway. Same shape _sendFileOverMSRP files a neighbour's file
        under, minus the offering.

        The status is DELIVERED rather than SENDING because this transfer is
        finished the moment it is filed. SENDING would leave a progress bar
        creeping toward an upload that is never going to happen, and
        FAILED_LOCAL would mark a recording that is safely on disc as lost.
        """
        from FileTransferCache import (FileTransferCache, guess_filetype,
                                       new_transfer_id)
        path = str(path)
        if not os.path.isfile(path):
            self.log_error('Cannot file the recording: %s is not a file' % path)
            return None
        try:
            size = os.path.getsize(path)
        except OSError as e:
            self.log_error('Cannot read the recording %s: %s' % (path, e))
            return None

        transfer_id = str(new_transfer_id())
        stamp = int(time.time() * 1000)
        if kind == 'video':
            # Never uploaded, so this name only ever appears on this
            # device -- but it is what recording_title() reads to put
            # "Video call recording" on the bubble instead of a stamp.
            extension = os.path.splitext(path)[1] or '.mov'
            filename = 'sylk-video-recording-%d%s' % (stamp, extension)
        else:
            extension = os.path.splitext(path)[1] or '.wav'
            filename = 'audio-recording-%d%s' % (stamp, extension)
        peer = str(self.conversation_peer_uri())
        meta = {
            'filename': filename,
            'filesize': size,
            'filetype': guess_filetype(path),
            'transfer_id': transfer_id,
            'sender': {'uri': str(self.account.id)},
            # Addressed to us, as an uploaded one is: the recording is ours,
            # and the bubble is drawn outgoing. It is FILED under the peer,
            # which is where anyone would look for the recording of a call
            # with them -- the two are different questions and the cache
            # answers the second one.
            'receiver': {'uri': str(self.account.id)},
            'direction': 'outgoing',
            'call_recording': True,
        }
        if duration:
            meta['duration'] = round(float(duration), 2)

        timestamp = ISOTimestamp.now()
        stored = FileTransferCache().store(meta, self.local_uri, peer, path)
        self.last_transfer_source = stored
        self.last_transfer_route = 'local'
        self.log_info('Recording %s (%s bytes) filed in the conversation with %s '
                      'as %s -- this device only, %s cannot carry it'
                      % (filename, size, peer, transfer_id, self.account.id))
        self._showOutgoingTransfer(meta, timestamp, stored, status=MSG_STATE_DELIVERED)
        # Nothing is in flight, so no progress bar: showing the bubble starts
        # one, and for a file that is already where it is going it would sit
        # at nought claiming to be uploading.
        self.chatViewController.clearTransferProgress(transfer_id)
        self._persistOutgoingTransfer(meta, timestamp, status=MSG_STATE_DELIVERED)
        # The waveform is measured, so keep it: noted locally exactly as
        # _sendCallRecordingPeaks does, minus the send. Without this the
        # strip is re-derived from the file on every launch.
        if peaks and (peaks.get('l') or peaks.get('r')):
            try:
                self.note_audio_metadata({'transfer_id': transfer_id,
                                          'peaks': {'l': list(peaks.get('l') or []),
                                                    'r': list(peaks.get('r') or [])},
                                          'spectrum': None})
            except Exception as e:
                self.log_error('Cannot note the waveform of %s: %s' % (transfer_id, e))
        return transfer_id

    @objc.python_method
    def _sealToSelf(self, text):
        """Armour text to this account's own key, or None.

        One key, ours. This is a note from us to our own devices about a
        file only we can hear, and every device of this account holds the
        key that opens it.
        """
        if self.my_public_key is None:
            return None
        try:
            cipher = pgpy.constants.SymmetricKeyAlgorithm.AES256
            sessionkey = cipher.gen_key()
            try:
                return str(self.my_public_key.encrypt(pgpy.PGPMessage.new(text),
                                                      cipher=cipher,
                                                      sessionkey=sessionkey))
            finally:
                del sessionkey
        except Exception as e:
            self.log_error('Cannot seal the call recording note: %s' % e)
            return None

    @objc.python_method
    def _sendToOwnDevices(self, body, content_type=LEGACY_LOCATION_CONTENT_TYPE):
        """Send a companion message to this account rather than to the peer.

        A viewer can only send to the person it is a conversation with, so
        anything addressed to ourselves goes through a viewer for our own
        address. Model-only: viewerForTarget never touches a window.
        """
        from SMSWindowManager import SMSWindowManager
        viewer = SMSWindowManager().viewerForTarget(
            SIPURI.parse(str('sip:%s' % self.account.id)),
            str(self.account.id), self.account)
        if viewer is None:
            return False
        viewer.sendMessage(body, content_type)
        return True

    @objc.python_method
    def _sendCallRecordingPeaks(self, transfer_id, peaks):
        """Ship a recording's waveform to our own devices.

        Same reason as the placement note and the same road: the server
        relays a fixed field set for a transfer and drops `peaks` with
        everything else, so the shape of a recording cannot travel with
        the recording. In clear, like every other waveform -- it is a
        picture of loudness over time, and mobile reads exactly this
        shape.

        Noted locally as well as sent, so our own bubble draws the strip
        it measured rather than measuring it again on the next launch.
        """
        if not peaks or not (peaks.get('l') or peaks.get('r')):
            return
        body = peaks_envelope(transfer_id, str(uuid.uuid4()), peaks, None,
                              str(self.account.id), ISOTimestamp.now())
        try:
            if self._sendToOwnDevices(body):
                self.log_info('Waveform for recording %s sent to our other devices '
                              '(%d bins)' % (transfer_id, len(peaks.get('l') or [])))
        except Exception as e:
            self.log_error('Cannot send the waveform of %s: %s' % (transfer_id, e))
        self.note_audio_metadata({'transfer_id': str(transfer_id),
                                  'peaks': {'l': list(peaks.get('l') or []),
                                            'r': list(peaks.get('r') or [])},
                                  'spectrum': None})

    @objc.python_method
    def _sendCallRecordingNote(self, transfer_id, duration):
        """Say which conversation a recording belongs in, to our own devices.

        The transfer itself cannot say it. The server rebuilds the envelope
        it broadcasts from the upload URL, so nothing we stamp on ours
        survives, and the addresses that do survive are our own at both
        ends. This note carries the answer on the same
        sylk-message-metadata pipeline that carries waveforms and replies,
        keyed on the transfer id -- and with the party sealed inside it,
        because who we called is exactly the part that should not be
        readable by anything the message passes through.

        Sent through a viewer for our OWN address: every device of this
        account receives it and files the recording, and nobody else is a
        recipient of anything.
        """
        body = call_recording_envelope(transfer_id, self.remote_uri, self.display_name,
                                       duration, ISOTimestamp.now(),
                                       encrypt=self._sealToSelf)
        if body is None:
            self.log_error('Cannot place recording %s: it cannot be sealed to this '
                           'account, and the party does not go out in clear' % transfer_id)
            return
        try:
            if not self._sendToOwnDevices(body):
                self.log_error('Cannot place recording %s: no conversation with this '
                               'account' % transfer_id)
                return
            self.log_info('Recording %s placed in the conversation with %s for our '
                          'other devices' % (transfer_id, self.remote_uri))
        except Exception as e:
            self.log_error('Cannot place recording %s: %s' % (transfer_id, e))

    @objc.python_method
    def sendVoiceRecording(self, path, duration, peaks):
        """Send a voice note made in the composer, waveform and all.

        Two messages, as mobile sends them and as this client already
        reads them: the transfer, then the shape of it. The second is not
        an optimisation -- the server relays a fixed field set for a
        transfer and drops a `peaks` field stamped on the envelope, so
        without the companion message the recipient draws a bare bar for
        the one kind of file where the waveform is the content.

        Returns the path the upload will actually read -- the cache's own
        copy of the take, or the take itself when the copy could not be
        made -- so the composer knows whether its temporary file is still
        load-bearing. None if nothing was sent.
        """
        if not self.confirmOutgoingAccount():
            return None
        transfer_id = self.sendFile(path, duration=duration)
        if transfer_id is None:
            return None
        if self.last_transfer_route == 'msrp':
            # No companion waveform message. This conversation now has an
            # envelope and a transfer id for an MSRP send, but the OTHER end
            # does not: they receive a plain audio file over a session, with
            # no id to match a peaks message against. Sending one would
            # leave them holding a waveform belonging to nothing.
            #
            # The path returned is the cache's copy, which is also what the
            # transfer is reading -- so the caller's temporary take is no
            # longer load-bearing and can go.
            return self.last_transfer_source
        if peaks and (peaks.get('l') or peaks.get('r')):
            self.send_audio_peaks(transfer_id, peaks)
        return self.last_transfer_source

    @objc.python_method
    def send_audio_peaks(self, transfer_id, peaks, spectrum=None):
        """Ship a recording's waveform on its own message.

        Noted locally as well as sent. The bubble for our own recording
        looks the shape up exactly where it looks up one that arrived, so
        recording it here is what makes our own voice note draw itself
        the same way on the next launch as it does now.
        """
        body = peaks_envelope(transfer_id, str(uuid.uuid4()), peaks, spectrum,
                              self.remote_uri, ISOTimestamp.now())
        self.sendMessage(body, LEGACY_LOCATION_CONTENT_TYPE)
        self.note_audio_metadata({'transfer_id': str(transfer_id),
                                  'peaks': {'l': list(peaks.get('l') or []),
                                            'r': list(peaks.get('r') or [])},
                                  'spectrum': spectrum})

    @objc.python_method
    def sendFile(self, path, duration=None, receiver=None, sender=None,
                 filename=None, extra=None, transfer_id=None):
        """Send one file. Returns its transfer id, or None.

        `duration` is the length of a recording, which nothing can read
        off the envelope: it is put there so the bubble's clock is right
        on the first draw instead of a beat later, once the player has
        opened the file to ask.

        `sender` and `receiver` are who the SERVER is told the file is
        from and for, and they are parameters because they are not always
        us and the person we are talking to: a call recording is addressed
        to this account, so that only our own devices receive it. `extra`
        is folded into the envelope -- `call_recording` is what makes a
        recording read as one on the local row, the only copy of this
        envelope that anything ever reads.
        """
        if self.isConferenceRoom():
            self.log_info('Not sending a file to conference room %s from the message pane' % getattr(self, 'remote_uri', None))
            return None
        if receiver is None:
            # not a call recording addressed to our own devices
            self.ensureContactForOutgoing()
        from SMSWindowManager import SMSWindowManager
        from FileTransferCache import (FileTransferCache, guess_filetype,
                                       new_transfer_id, upload_url)

        path = str(path)
        if not os.path.isfile(path):
            # A folder can be dragged in as easily as a file, and os.path
            # .getsize() answers for one without complaining.
            self.log_info('Not sending %s: not a file' % path)
            return None
        try:
            size = os.path.getsize(path)
        except OSError as e:
            self.log_error('Cannot send %s: %s' % (path, e))
            self.chatViewController.showSystemMessage(
                NSLocalizedString("Cannot read %s", "Label") % os.path.basename(path),
                ISOTimestamp.now(), is_error=True)
            return None

        base = SMSWindowManager().fileTransferBaseURL(self.account)
        if not base:
            # No upload service on this account -- a Bonjour neighbour has
            # none by definition, and neither does a plain SIP proxy. That
            # is not "this file cannot be sent": it is the case MSRP was
            # made for, so the file is offered to the other party directly
            # rather than the conversation refusing it.
            return self._sendFileOverMSRP(path)

        # The filename travels in a URL and becomes a path on the other
        # side, so the same normalisation mobile applies is applied here:
        # spaces and colons out, no leading dots or slashes.
        filename = re.sub(r'[\s:]', '_', filename or os.path.basename(path)).lstrip('./') \
            or ('file-%s' % new_transfer_id())

        # Given, when the caller has already had to say the id out loud:
        # a call recording announces where it belongs BEFORE it is
        # uploaded, and that announcement names the transfer.
        transfer_id = str(transfer_id or new_transfer_id())
        sender = str(sender or self.account.id)
        receiver = str(receiver or self.remote_uri)
        meta = {
            'filename': filename,
            'filesize': size,
            'filetype': guess_filetype(path),
            'transfer_id': transfer_id,
            'sender': {'uri': sender},
            'receiver': {'uri': receiver},
            'direction': 'outgoing',
            'url': upload_url(base, sender, receiver, transfer_id, filename),
        }
        if duration:
            meta['duration'] = round(float(duration), 2)
        if extra:
            meta.update(extra)

        timestamp = ISOTimestamp.now()
        self.log_info('Sending %s (%s bytes) %sto %s as %s'
                      % (filename, size,
                         '' if sender == str(self.account.id) else 'as %s ' % sender,
                         receiver, transfer_id))
        # Filed before anything else happens: from here on this is a file
        # the conversation holds, exactly like one that arrived, so the
        # bubble opens it rather than offering to fetch it back off the
        # server -- and the upload reads our copy, so moving the original
        # mid-transfer cannot break it.
        if receiver == str(self.account.id):
            # Uploaded to ourselves: a call recording. The server will
            # broadcast it back to this device too, and that copy must not
            # be taken in -- see SMSWindowManager.noteOwnSelfTransfer.
            try:
                SMSWindowManager().noteOwnSelfTransfer(transfer_id)
            except Exception as e:
                self.log_error('Cannot note our own transfer %s: %s' % (transfer_id, e))
        stored = FileTransferCache().store(meta, self.local_uri, self.remote_uri, path)
        # What the upload will read. Normally the cache's copy, but the
        # cache falls back to the original when it cannot make one, and a
        # caller holding a temporary file needs to know which of the two
        # it just handed over before deleting anything.
        self.last_transfer_source = stored
        self.last_transfer_route = 'web'
        self._showOutgoingTransfer(meta, timestamp, stored)
        self._uploadTransfer(meta, stored, timestamp)
        return transfer_id

    @objc.python_method
    def _sendFileOverMSRP(self, path):
        """Offer a file straight to the other party. Its transfer id, or None.

        The road for an account with no file transfer service -- a Bonjour
        neighbour above all, where there is no server to leave the file on.

        It used to leave nothing behind but a line of text saying a file
        had gone that way. The file was in the conversation and the
        conversation could not show it: no bubble, no picture, nothing to
        open, and after a restart no trace at all.

        So it is filed exactly as a served transfer is -- the same
        application/sylk-file-transfer envelope, the same history row, the
        same bubble, and a copy in the transfer cache under this
        conversation. The one field it cannot have is `url`: nothing was
        uploaded anywhere, and the copy in the cache IS the file. That is
        what the renderer looks for first anyway, so a picture sent to a
        neighbour draws from disc rather than being offered for download
        from a server that does not exist.

        The copy is also what goes on the wire, so the user moving or
        deleting the original mid-transfer cannot break it, and deleting
        the conversation takes the copy with it like any other.
        """
        name = os.path.basename(path)

        if not self.canSendFilesOverMSRP():
            self.log_error('No file transfer service is configured for %s and '
                           'file transfers are disabled' % self.account.id)
            self.chatViewController.showSystemMessage(
                NSLocalizedString("This account has no file transfer service", "Label"),
                ISOTimestamp.now(), is_error=True)
            return None

        try:
            size = os.path.getsize(path)
        except OSError as e:
            self.log_error('Cannot read %s: %s' % (path, e))
            return None

        from FileTransferCache import (FileTransferCache, guess_filetype,
                                       new_transfer_id)
        transfer_id = str(new_transfer_id())
        filename = re.sub(r'[\s:]', '_', name).lstrip('./') or ('file-%s' % transfer_id)
        meta = {
            'filename': filename,
            'filesize': size,
            'filetype': guess_filetype(path),
            'transfer_id': transfer_id,
            'sender': {'uri': str(self.account.id)},
            'receiver': {'uri': str(self.conversation_peer_uri())},
            'direction': 'outgoing',
        }

        timestamp = ISOTimestamp.now()
        stored = FileTransferCache().store(meta, self.local_uri,
                                           self.conversation_peer_uri(), path)
        self.last_transfer_route = 'msrp'
        self.last_transfer_source = stored

        if not self.bonjourNeighbourIsOnline():
            # Held, exactly as a message written to an absent neighbour is
            # held. The copy is already made and the bubble is already
            # drawn, so the file is in the conversation from this moment --
            # what waits is the session that carries it, and there is no
            # session to be had with a machine that is not on the network.
            self.log_info('File %s (%s bytes) waits for Bonjour neighbour %s as %s'
                          % (filename, size, self.instance_id, transfer_id))
            self._showOutgoingTransfer(meta, timestamp, stored, status=MSG_STATE_FAILED_LOCAL)
            # Nothing is in flight, so no progress bar: showing the bubble
            # attaches the local file and starts one, which for a file that
            # has not been offered to anybody would sit at nought claiming
            # to be uploading. The pending clock is the honest report.
            self.chatViewController.clearTransferProgress(transfer_id)
            self._persistOutgoingTransfer(meta, timestamp, status=MSG_STATE_FAILED_LOCAL)
            self.pending_transfers[transfer_id] = (meta, stored)
            return transfer_id

        self._showOutgoingTransfer(meta, timestamp, stored)
        self._persistOutgoingTransfer(meta, timestamp)
        if not self._startTransfer(transfer_id, stored, name):
            return None
        return transfer_id

    @objc.python_method
    def _startTransfer(self, transfer_id, stored, name):
        """Hand one file to an MSRP session. True when it was accepted."""
        self.log_info('Sending %s to %s over MSRP as %s'
                      % (stored, self.remote_uri, transfer_id))
        try:
            NSApp.delegate().contactsWindowController.sessionControllersManager \
                .send_files_to_contact(self.account, self.target_uri, [stored],
                                       instance_id=self.instance_id,
                                       transfer_id=transfer_id)
        except Exception as e:
            self.log_error('Cannot send %s over MSRP: %s' % (name, e))
            self.chatViewController.showSystemMessage(
                NSLocalizedString("Cannot send %s", "Label") % name,
                ISOTimestamp.now(), is_error=True)
            return False
        # What ties the transfer session's completion back to this bubble.
        # MSRP reports by file path -- there is no id shared between the
        # two -- so the path we handed it is the only handle there is.
        self.msrp_transfers[stored] = transfer_id
        return True

    @objc.python_method
    def _restorePendingTransfer(self, transfer_id, body):
        """Put a file that never went out back on the waiting list.

        Read off the stored envelope at replay, so a transfer written to an
        absent neighbour survives a restart the way a pending message does.
        Only if the copy is still on this disc: without the file there is
        nothing to send, and the row would wait for ever.
        """
        from FileTransferCache import FileTransferCache
        try:
            meta = json.loads(body)
        except (TypeError, ValueError) as e:
            self.log_error('Cannot read the stored transfer %s: %s' % (transfer_id, e))
            return
        stored = FileTransferCache().local_file(meta, self.local_uri,
                                                self.conversation_peer_uri())
        if stored is None:
            self.log_info('File %s is no longer here; it cannot be sent' % transfer_id)
            return
        self.pending_transfers[transfer_id] = (meta, stored)
        self.log_info('File %s is waiting for %s' % (transfer_id, self.remote_uri))
        if self.bonjourNeighbourIsOnline() and not self.routes:
            self.lookup_destination(self.target_uri)

    @objc.python_method
    def resend_pending_transfers(self):
        """Start the transfers that were waiting for the peer to appear.

        Called where resend_pending is, and for the same reason: a route
        existing is the event that unblocks both. A file differs from a
        message only in that the waiting is done by the session rather than
        by the sending queue.
        """
        if not self.pending_transfers or not self.bonjourNeighbourIsOnline():
            return
        for transfer_id, (meta, stored) in list(self.pending_transfers.items()):
            if not os.path.exists(stored):
                # The copy is gone -- the conversation was deleted, or the
                # cache was cleared. There is nothing left to send and
                # nothing to be done about it.
                self.log_info('File %s is no longer here; not sending it' % transfer_id)
                self.pending_transfers.pop(transfer_id, None)
                self.update_message_status(transfer_id, MSG_STATE_FAILED)
                continue
            self.pending_transfers.pop(transfer_id, None)
            if self._startTransfer(transfer_id, stored, meta.get('filename') or transfer_id):
                self.update_message_status(transfer_id, MSG_STATE_SENDING)
                # It is going now, so the bubble gets a bar at nought rather
                # than keeping the clock it waited under. The session's own
                # progress notifications move it from here.
                self.chatViewController.setTransferProgress(transfer_id, 0.0)

    @objc.python_method
    @run_in_gui_thread
    def noteCallRecord(self, record):
        """Draw a call another of our devices reported, now, in this transcript.

        The row is already written and merged by the caller; this is the
        bubble. Without it a call finishing on the phone while its
        conversation is open on the desktop shows up only when the window
        is closed and opened again -- and a missed call the phone then
        answered goes on saying "Missed call" in front of the user.

        Updating one already drawn goes through the transcript's own merge,
        so it lands on the record the bubble is holding rather than
        replacing it: another device's copy is better informed about some
        fields and worse about others.
        """
        if self.chatViewController is None:
            return
        msgid = str(record.get('sessionId') or '')
        if not msgid:
            return

        if self.chatViewController.hasRenderedMessage(msgid):
            self.chatViewController.updateCallMessage(msgid, record)
            return

        direction = str(record.get('direction') or 'incoming')
        if direction == 'outgoing':
            sender_name = None
            icon = NSApp.delegate().contactsWindowController.iconPathForSelf()
        else:
            sender_name = self.peer_display_name() or self.display_remote_uri()
            icon = NSApp.delegate().contactsWindowController.iconPathForURI(str(self.remote_uri))
        try:
            timestamp = ISOTimestamp(record.get('startTime') or str(ISOTimestamp.now()))
        except Exception:
            timestamp = ISOTimestamp.now()

        self.msg_id_list.add(msgid)
        self.chatViewController.showCallMessage(msgid, msgid, direction, sender_name,
                                                icon, record, timestamp,
                                                state=MSG_STATE_DELIVERED)

    @objc.python_method
    @run_in_gui_thread
    def noteIncomingTransfer(self, meta, timestamp):
        """Draw a file that arrived over MSRP, now, in the open transcript.

        The row is already written by the caller; this is the bubble. Kept
        here rather than done by the manager because drawing into a
        transcript is the viewer's business, and msg_id_list has to learn
        the id or the next history replay will draw the file a second time.
        """
        transfer_id = meta.get('transfer_id')
        if not transfer_id or transfer_id in self.msg_id_list:
            return
        self.msg_id_list.add(transfer_id)
        sender_name = self.peer_display_name() or self.display_remote_uri()
        icon = NSApp.delegate().contactsWindowController.iconPathForURI(str(self.remote_uri))
        self.chatViewController.showMessage(
            transfer_id, transfer_id, 'incoming', sender_name, icon,
            json.dumps(meta), timestamp, state=MSG_STATE_DELIVERED, media_type='sms')

    @objc.python_method
    def _transferIdForSession(self, session):
        """Which of our bubbles this transfer session belongs to, or None."""
        try:
            path = session.ft_info.file_path
        except AttributeError:
            return None
        return (self.msrp_transfers or {}).get(path)

    @objc.python_method
    def _noteTransferState(self, sender):
        """Log a transfer's state where the conversation can be read.

        The transfer session logs under its own name -- "[Outgoing file
        transfer with 76324180@192.168.3.50]" -- which is an address, and
        for a Bonjour neighbour a different address every session. Reading
        what happened to a file someone sent therefore meant matching two
        unrelated log prefixes by timestamp.

        The state, not the notification: four of them report progress and
        three of those fire repeatedly, so a line is written only when
        ft_info.status actually moves.
        """
        transfer_id = self._transferIdForSession(sender)
        if transfer_id is None:
            return                      # somebody else's transfer
        try:
            state = str(sender.ft_info.status or '')
        except AttributeError:
            return
        if not state or (self.msrp_transfer_states or {}).get(transfer_id) == state:
            return
        self.msrp_transfer_states[transfer_id] = state
        self.log_info('File transfer %s is %s' % (transfer_id, state))

    @objc.python_method
    def _NH_BlinkFileTransferDidStart(self, sender, data):
        self._noteTransferState(sender)

    @objc.python_method
    def _NH_BlinkFileTransferUpdate(self, sender, data):
        self._noteTransferState(sender)

    @objc.python_method
    def _NH_BlinkFileTransferProgress(self, sender, data):
        self._noteTransferState(sender)
        transfer_id = self._transferIdForSession(sender)
        if transfer_id is None:
            return
        # Pushed rather than polled: the progress bar normally asks the
        # transfer cache, which only knows about NSURLSession uploads, so
        # an MSRP transfer showed a bar that never moved.
        try:
            self.chatViewController.setTransferProgress(
                transfer_id, float(data.progress) / 100.0)
        except (AttributeError, TypeError, ValueError):
            pass

    @objc.python_method
    def _NH_BlinkFileTransferDidEnd(self, sender, data):
        """Mark an MSRP transfer of ours delivered, or failed.

        Without this the bubble kept its sending clock for ever: nothing
        else in this conversation hears from an MSRP transfer again, and
        the File Transfers window it does report to is somewhere else
        entirely.
        """
        transfer_id = (self.msrp_transfers or {}).get(getattr(data, 'file_path', None))
        if transfer_id is None:
            return                      # somebody else's transfer
        self._noteTransferState(sender)
        self.msrp_transfers.pop(data.file_path, None)
        self.msrp_transfer_states.pop(transfer_id, None)
        failed = bool(getattr(data, 'error', False))
        self.update_message_status(transfer_id,
                                   MSG_STATE_FAILED if failed else MSG_STATE_DELIVERED)
        # Takes the progress bar off the bubble and clears upload_pending,
        # which is what draws "Uploading ...". Marking the message delivered
        # does not touch either, so without this a file that arrived long
        # ago kept a bar over it saying it was still going.
        self.chatViewController.clearTransferProgress(transfer_id)
        self.log_info('File transfer %s %s' % (transfer_id, 'failed' if failed else 'delivered'))

    @objc.python_method
    def _showOutgoingTransfer(self, meta, timestamp, path, status=MSG_STATE_SENDING):
        """Put the bubble up before the upload starts.

        The file is the user's own, already on disc: waiting for a round
        trip to the server before showing anything would make sending feel
        broken on a slow link.

        `status` is MSG_STATE_FAILED_LOCAL for a transfer that has not been
        started at all because the peer is not reachable -- the same
        pending clock a message gets, drawn from the same state.
        """
        icon = NSApp.delegate().contactsWindowController.iconPathForURI(str(self.account.id))
        body = json.dumps(meta)
        self.msg_id_list.add(meta['transfer_id'])
        self.chatViewController.showMessage(
            meta['transfer_id'], meta['transfer_id'], 'outgoing', None, icon, body,
            timestamp, state=status, media_type='sms')
        # The bubble renders from the local copy while it goes up: the
        # remote URL does not exist yet, and a picture the user just chose
        # should be visible immediately.
        try:
            self.chatViewController.attachLocalMedia(meta['transfer_id'], path)
        except Exception as e:
            self.log_debug('Cannot preview %s: %s' % (path, e))

    @objc.python_method
    @run_in_green_thread
    def _uploadTransfer(self, meta, path, timestamp):
        """Encrypt if we can, upload, then record what happened.

        Green-threaded because encrypting reads and armours the whole file,
        which must not happen on the GUI thread.
        """
        from FileTransferCache import FileTransferCache, MAX_ENCRYPT_BYTES

        cache = FileTransferCache()
        upload_path = path
        encryption_failure = None
        try:
            if self._canEncryptFile(meta):
                cache.note_upload_phase(meta, 'encrypt')
                self._noteTransferProgress(meta)
                # in a thread: this green thread runs in the reactor thread (SIP, DNS lookups)
                encrypted = wait_for_thread(self._encryptFileForUpload, path, meta)
                if encrypted is None:
                    raise RuntimeError('no encrypted copy was made')
                if encrypted is not None:
                    upload_path = encrypted
                    # Both the name and the URL gain the suffix: that is
                    # how every Sylk client recognises an encrypted
                    # transfer, including this one on the way back in.
                    meta['filename'] = meta['filename'] + '.asc'
                    meta['url'] = meta['url'] + '.asc'
                    meta['encrypted'] = True
                    try:
                        meta['filesize'] = os.path.getsize(encrypted)
                    except OSError:
                        pass
        except Exception as e:
            encryption_failure = 'Encryption failed: %s: %s' % (e.__class__.__name__, e)
            self.log_error('Cannot encrypt %s, not uploading it: %s' % (meta.get('filename'), e))

        self._persistOutgoingTransfer(meta, timestamp)

        if encryption_failure:
            # Not uploaded in the clear: the same rule as a text message.
            self._transferFinished(meta, False, encryption_failure, path, path)
            return

        def finished(ok, detail):
            self._transferFinished(meta, ok, detail, upload_path, path)

        cache.note_upload_phase(meta, 'upload')
        self._noteTransferProgress(meta)
        cache.upload(meta, upload_path, finished, token=self._apiToken())

    @objc.python_method
    def _apiToken(self):
        """This account's API token, or None.

        The one the server hands out over SIP as
        application/sylk-api-token and that history sync already presents
        on every journal page. The upload endpoint takes the same one.
        """
        try:
            token = self.account.sms.history_token
        except AttributeError:
            return None
        # Not str(token) or None: the setting is None until the server
        # issues one, and str(None) is 'None' -- a perfectly truthy string
        # that would go out as a credential and come back 401.
        return str(token) if token else None

    @objc.python_method
    def _isSelfTransfer(self, meta):
        """Whether this transfer is addressed to us rather than to them.

        Read off the envelope rather than carried in a parameter: the
        envelope is what the server acts on, so anything deciding how to
        treat the file should be deciding from the same thing.
        """
        try:
            return str(meta.get('receiver', {}).get('uri') or '') == str(self.account.id)
        except AttributeError:
            return False

    @objc.python_method
    def _receiver_uri(self, meta):
        """The address a transfer goes to, the conversation's own when it
        does not say or is addressed to us."""
        if self._isSelfTransfer(meta):
            return self.target_uri
        try:
            return self._peer_uri(str(meta.get('receiver', {}).get('uri') or ''))
        except AttributeError:
            return self.target_uri

    @objc.python_method
    def _receiver_key(self, meta):
        """The key of the address the file goes to, which the conversation may
        have left while the file was being prepared."""
        return self.public_key_for(self._receiver_uri(meta))

    @objc.python_method
    def _canEncryptFile(self, meta):
        from FileTransferCache import MAX_ENCRYPT_BYTES
        try:
            if not self.account.sms.enable_pgp:
                return False
        except AttributeError:
            return False                # an account with no SMS settings
        if self._isSelfTransfer(meta):
            # Sealed to us and nobody else. The other party's key has no
            # business on a file they are not being sent.
            if self.my_public_key is None:
                return False
        elif self._receiver_key(meta) is None:
            return False
        try:
            return int(meta.get('filesize') or 0) <= MAX_ENCRYPT_BYTES
        except (TypeError, ValueError):
            return False

    @objc.python_method
    def _encryptFileForUpload(self, path, meta):
        """An armoured PGP copy beside the original, or None.

        Encrypted to the recipient and to ourselves, so the file remains
        readable on this account's other devices -- the same pair of keys
        a text message goes out under.
        """
        target = os.path.join(tempfile.gettempdir(),
                              '%s.asc' % meta['transfer_id'])
        # In the PGP worker when there is one: pgpy armours one bit at a time,
        # holding the GIL for seconds on a big file (PGPFiles)
        import PGPFiles
        receiver_key = None if self._isSelfTransfer(meta) else self._receiver_key(meta)
        keys = [str(self.my_public_key)] if self._isSelfTransfer(meta) else \
            [str(receiver_key)] + ([str(self.my_public_key)] if self.my_public_key else [])
        if PGPFiles.encrypt_file(path, target, keys):
            self.log_info('Encrypted %s for upload (%s bytes)'
                          % (meta['filename'], os.path.getsize(target)))
            return target

        with open(path, 'rb') as f:
            data = f.read()

        # format='b' is not optional. Left to itself pgpy sniffs the bytes
        # and calls anything ASCII-shaped text, then DECODES it -- the
        # sender-side twin of the bug that made incoming photographs
        # undecodable. Saying binary keeps every byte exactly as it was.
        # Reading the file here rather than passing file=True also keeps
        # the local path out of the literal packet's filename field.
        pgp_message = pgpy.PGPMessage.new(data, format='b')
        cipher = pgpy.constants.SymmetricKeyAlgorithm.AES256
        sessionkey = cipher.gen_key()
        try:
            if self._isSelfTransfer(meta):
                # One key, ours. A recording of a call is not the other
                # party's to open -- they were there -- and sealing it to
                # their key as well would hand them exactly that.
                encrypted = self.my_public_key.encrypt(pgp_message, cipher=cipher,
                                                       sessionkey=sessionkey)
            else:
                encrypted = receiver_key.encrypt(pgp_message, cipher=cipher,
                                                    sessionkey=sessionkey)
                if self.my_public_key:
                    encrypted = self.my_public_key.encrypt(encrypted, cipher=cipher,
                                                           sessionkey=sessionkey)
        finally:
            del sessionkey

        with open(target, 'w') as f:
            f.write(str(encrypted))
        self.log_info('Encrypted %s for upload (%s bytes)'
                      % (meta['filename'], os.path.getsize(target)))
        return target

    @objc.python_method
    def _persistOutgoingTransfer(self, meta, timestamp, status=MSG_STATE_SENDING):
        """Store the row under the transfer id.

        The server replicates the message it emits back to us with that
        same id, so the journal folds into this row instead of drawing the
        transfer a second time.
        """
        receiver = self._receiver_uri(meta)
        recipient = ChatIdentity(receiver, self.display_name)
        mInfo = MessageInfo(
            meta['transfer_id'], call_id=meta['transfer_id'], direction='outgoing',
            sender=ChatIdentity(self.account.uri, self.account.display_name),
            recipient=recipient, timestamp=timestamp, content=json.dumps(meta),
            content_type=FILE_TRANSFER_CONTENT_TYPE, status=status,
            encryption='verified' if meta.get('encrypted') else '',
        )
        self.message_peers[mInfo.id] = receiver
        self.add_to_history(mInfo, peer_uri=receiver)

    @objc.python_method
    @run_in_gui_thread
    def _transferFinished(self, meta, ok, detail, upload_path, source_path):
        from FileTransferCache import FileTransferCache
        if upload_path != source_path:
            try:
                os.remove(upload_path)
            except OSError:
                pass

        state = MSG_STATE_DELIVERED if ok else MSG_STATE_FAILED
        if ok:
            self.log_info('Uploaded %s (%s)' % (meta.get('filename'), detail))
        else:
            self.log_error('Upload of %s failed: %s' % (meta.get('filename'), detail))
            if detail == 'HTTP 401':
                # The token this account holds is not the one the server
                # has. Ask for another, exactly as history sync does on
                # the same answer -- otherwise every upload from here on
                # fails the same way and nothing ever asks why.
                try:
                    from SMSWindowManager import SMSWindowManager
                    SMSWindowManager().requestUploadToken(self.account)
                except Exception as e:
                    self.log_error('Cannot request a new API token: %s' % e)
        self.history.update_message_status(meta['transfer_id'], state,
                                           failure_reason=None if ok else detail)
        self.chatViewController.markMessage(meta['transfer_id'], state)
        self.chatViewController.clearTransferProgress(meta['transfer_id'])
        if not ok:
            self.chatViewController.showSystemMessage(
                NSLocalizedString("Could not send %s: %s", "Label")
                % (meta.get('filename'), detail),
                ISOTimestamp.now(), is_error=True)

    @objc.python_method
    @run_in_gui_thread
    def _noteTransferProgress(self, meta):
        self.chatViewController.startTransferProgressTimer()

    @objc.python_method
    def filed_under(self, peer_uri=None):
        """The key a message exchanged with this address is filed under."""
        if peer_uri is None or self._peer_uri(peer_uri) is self.target_uri:
            return self.conversation_peer_uri()
        return address_of(peer_uri)

    @objc.python_method
    def add_to_history(self, message, stamps_conversation_time=True, unread=False, peer_uri=None):
        #self.log_info('%s %s message %s saved with status %s' % (message.direction.title(), message.content_type, message.id, message.status))
        # writes the record to the sql database
        cpim_to = format_identity_to_string(message.recipient, format='full') if message.recipient else ''
        cpim_from = format_identity_to_string(message.sender, format='full') if message.sender else ''
        cpim_timestamp = str(message.timestamp)
        
        remote_uri = self.filed_under(peer_uri)
        self.msg_id_list.add(message.id)

        self.history.add_message(message.id, 'sms', self.local_uri, remote_uri, message.direction, cpim_from, cpim_to, cpim_timestamp, message.content.decode(), message.content_type, "0", message.status, call_id=message.call_id, encryption=message.encryption,
                                 read=0 if (unread and message.direction == 'incoming') else 1)

        if stamps_conversation_time:
            try:
                from SMSWindowManager import SMSWindowManager
                manager = SMSWindowManager()
                manager.noteMessageTime(remote_uri, message.timestamp)
                # And put the other party in the Messages group, on the same
                # condition. A conversation handled by an open viewer stores
                # its messages here rather than through the manager, so this
                # was the one path into the history table that never filed
                # its contact: a chat started with a contact created a moment
                # ago left them out of the list entirely. The flag is the
                # right test for both -- it already means "this row is a
                # message", so the read receipts and reply links that must
                # not reorder the list must not create a row in it either.
                manager.fileConversationContact(remote_uri, self.account)
            except Exception as e:
                self.log_debug('Cannot record the conversation time for %s: %s' % (remote_uri, e))

    @objc.python_method
    def _receiptAllowed(self, timestamp):
        """Whether a receipt may be sent for a message sent at timestamp: not
        for one older than this device's first sync of the account minus its
        recent days (SMSWindowManager.receiptAllowed)."""
        try:
            from SMSWindowManager import SMSWindowManager
            return SMSWindowManager().receiptAllowed(self.account, timestamp)
        except Exception as e:
            self.log_debug('Cannot tell whether a receipt may be sent: %s' % e)
            return True

    @objc.python_method
    def sendIMDNNotification(self, message_id, event):
        if not self.account.sms.enable_imdn:
            return

        # to whoever wrote it, which is not always where the conversation is now
        recipient_uri = self.message_peers.get(message_id) or self.target_uri
        if self.account is BonjourAccount():
            recipient_uri = self.target_uri
        notification = DisplayNotification('displayed') if event == 'displayed' else DeliveryNotification(event)
        content = IMDNDocument.create(message_id=message_id, datetime=ISOTimestamp.now(), recipient_uri=recipient_uri, notification=notification)
        #self.log_info('Composing IMDN %s for message %s' % (event, message_id))
        self.sendMessage(content, IMDNDocument.content_type, recipient_uri=recipient_uri)

    @objc.python_method
    def sendMyPublicKey(self, force=False):
        if self.public_key_sent and not force:
            return

        if not self.account.sms.enable_pgp:
            return

        if not self.account.sms.private_key or not self.private_key:
            return

        public_key_path = "%s/%s.pubkey" % (self.keys_path, self.account.id)

        try:
            public_key = open(public_key_path, 'rb').read()
        except Exception as e:
            BlinkLogger().log_info('Cannot import my own PGP public key: %s' % str(e))
        else:
            self.log_debug('Send my public key')
            self.public_key_sent = True
            self.sendMessage(public_key.decode(), 'text/pgp-public-key')

    @objc.python_method
    def ensureContactForOutgoing(self):
        """File the address book contact a conversation opened without one.

        A conversation opened from the search box has no contact until the
        user sends something; this is that moment. Machinery (receipts,
        typing, key exchange) never comes through here.
        """
        if self.contact is not None or self.account is BonjourAccount() or self.isConferenceRoom():
            return
        if self.remote_uri == self.local_uri:
            return
        try:
            self.contact = SMSWindowManager.SMSWindowManager().getContact(self.remote_uri, addGroup=True)
        except Exception as e:
            self.log_error('Cannot add a contact for %s: %s' % (self.remote_uri, e))

    @objc.python_method
    @run_in_gui_thread
    def sendMessage(self, content, content_type="text/plain", timestamp=None,
                    reply_to=None, recipient_uri=None):
        """Queue a message. Returns its id, or None if nothing was queued.

        `reply_to` is the id of the message being answered: the companion
        link goes out just before the reply, so the peer has it in hand
        when the reply arrives.

        `recipient_uri` is for what is sent about a message exchanged with
        another address of the contact; the default is the conversation's.
        """
        if self.isConferenceRoom():
            # a room is joined over MSRP, never sent SIP MESSAGEs
            self.log_debug('Not sending %s to conference room %s' % (content_type, getattr(self, 'remote_uri', None)))
            return None
        if (not isinstance(content, OTRInternalMessage)
                and content_type not in CONTROL_CONTENT_TYPES
                and content_type not in (IMDNDocument.content_type, IsComposingDocument.content_type)):
            self.ensureContactForOutgoing()
        # entry point for sending messages, they will be added to self.outgoing_queue
        status = MSG_STATE_FAILED_LOCAL if self.paused else 'queued'

        if self.last_route:
            self.start_queue()
        elif not self.dns_lookup_in_progress:
            # resolve on demand -- covers messages, IMDN receipts, is-composing
            # and PGP key exchange, none of which happen on open
            self.lookup_destination(self.target_uri)

        if host.default_ip:
            if isinstance(content, OTRInternalMessage):
                content.recipient = ChatIdentity(self.target_uri, self.display_name)
                self.outgoing_queue.put(content)
                return
        else:
            status = MSG_STATE_FAILED_LOCAL

        # An edit resends under the original moment so the message keeps its
        # place in the conversation; everything else is stamped now.
        if timestamp is None:
            timestamp = ISOTimestamp.now()
        else:
            try:
                timestamp = ISOTimestamp(timestamp)
            except Exception:
                timestamp = ISOTimestamp.now()
        content = content.decode() if isinstance(content, bytes) else content
        id = str(uuid.uuid4()) # use IMDN compatible id

        if reply_to:
            # Before the reply itself, and never recursively: the link is
            # sent with reply_to unset, so it cannot spawn one of its own.
            self.send_reply_link(id, reply_to, timestamp)

        if self.encryption.active:
            encryption = 'verified' if self.encryption.verified else 'unverified'
        elif self.pgp_encrypted:
            encryption = 'verified'
        else:
            encryption = ''

        recipient = ChatIdentity(recipient_uri or self.target_uri, self.display_name)

        mInfo = MessageInfo(id, sender=self.account, recipient=recipient, timestamp=timestamp, content_type=content_type, content=content, status=status, encryption=encryption)

        if self.is_renderable(mInfo):
            icon = NSApp.delegate().contactsWindowController.iconPathForSelf()
            self.chatViewController.showMessage('', id, 'outgoing', None, icon, content, timestamp, state=status, media_type='sms', encryption=encryption)

            self.message_peers[mInfo.id] = recipient.uri
            self.add_to_history(mInfo)
            self.messages[mInfo.id] = mInfo
        
        if content_type in ('application/sylk-message-remove', 'application/sylk-conversation-read', 'application/sylk-conversation-remove',
                            LEGACY_LOCATION_CONTENT_TYPE):
            # Stored, but it does not move the conversation. None of these
            # is a message: a removal, a read receipt, and -- the only
            # flavour of the metadata type this client sends -- a reply
            # link, a waveform or a note saying which conversation a
            # recording belongs in. A recording made in a call with
            # someone else sends two of them to our OWN address, and with
            # the clock stamped they pushed a conversation with ourselves
            # to the top of the contact list for a recording that lives in
            # somebody else's.
            self.add_to_history(mInfo, stamps_conversation_time=False)
            self.messages[mInfo.id] = mInfo

        if mInfo.status != MSG_STATE_FAILED_LOCAL:
             # we can only send 'application/sylk-conversation-read' to our own account
             if (content_type == 'application/sylk-conversation-read' and self.account.sip.always_use_my_proxy) or content_type != 'application/sylk-conversation-read':
                 #self.log_info('Adding outgoing %s %s message %s to the sending queue' % (id, status, content_type))
                 mInfo.queued = True
                 self.outgoing_queue.put(mInfo)

        # Say so. A message to a neighbour who is not on the network goes
        # onto a stopped queue and nothing else writes a line about it --
        # the send is never attempted, so there is no failure to report and
        # no route lookup to fail. From the log it looked as though nothing
        # had happened at all.
        if self.is_renderable(mInfo) and not self.bonjourNeighbourIsOnline():
            self.log_info('Message %s is waiting for Bonjour neighbour %s to come '
                          'back on this network' % (id, self.instance_id))

        if host.default_ip and (not self.last_route or self.paused):
             self.lookup_destination(self.target_uri)

        return id

    @objc.python_method
    def lookup_destination(self, uri):
        if self.dns_lookup_in_progress:
            return

        self.dns_lookup_in_progress = True

        if host is None or host.default_ip is None:
            self.setRoutesFailed(NSLocalizedString("No Internet connection", "Label"))
            return

        if self.account is BonjourAccount():
            if not self.bonjour_lookup_enabled:
                # Cleared on the way out, like every other exit from this
                # method. Leaving it set meant the first lookup after the
                # neighbour went away latched dns_lookup_in_progress on for
                # good: every later call returned at the top, so when they
                # came back the route was never resolved and the messages
                # held for them were never sent. The bug was unreachable
                # until this flag started being turned off at all.
                self.dns_lookup_in_progress = False
                return

            # online_only: an offline row restored from history carries a
            # loopback placeholder for an address, and routing to it would
            # send the message to ourselves instead of leaving it pending
            # for the neighbour to come back.
            blink_contact = NSApp.delegate().contactsWindowController.getBonjourContact(
                self.instance_id, str(uri), online_only=True)

            if blink_contact:
                uri = SIPURI.parse(str(blink_contact.uri))
                route = Route(address=uri.host, port=uri.port, transport=uri.transport, tls_name=self.account.sip.tls_name or uri.host)
                self.target_uri = uri
                self.log_info('Found Bonjour neighbour %s with uri %s' % (self.instance_id, str(self.target_uri)))
                self.setRoutesResolved([route])
            else:
                self.setRoutesFailed('Bonjour neighbour %s not found' % self.instance_id)
            return
        key = self.route_cache_key(uri)
        cached = SMSWindowManager.SMSWindowManager().cachedRoutes(key)
        if cached:
            self.dns_lookup_in_progress = False
            self.log_info('Reusing cached route for %s' % key[1])
            self.setRoutesResolved(cached)
            return

        self.log_info("Lookup destination for %s" % uri)
        self.lookup_dns(uri)

    @objc.python_method
    def lookup_inputs(self, target_uri):
        """The (uri, tls_name) a DNS lookup for this target would use.

        Single source of truth: both the lookup and the route-cache key are
        derived from this, so the key can never describe something other than
        what was actually resolved.
        """
        tls_name = target_uri.host.decode()
        if self.account is not BonjourAccount():
            if self.account.id.domain == target_uri.host.decode():
                tls_name = self.account.sip.tls_name or self.account.id.domain
            elif "isfocus" in str(target_uri) and target_uri.host.decode().endswith(self.account.id.domain):
                tls_name = self.account.conference.tls_name or self.account.sip.tls_name or self.account.id.domain
        else:
            if "isfocus" in str(target_uri) and self.account.conference.tls_name:
                tls_name = self.account.conference.tls_name

        if self.account.sip.outbound_proxy is not None:
            proxy = self.account.sip.outbound_proxy
            uri = SIPURI(host=proxy.host, port=proxy.port, parameters={'transport': proxy.transport})
            tls_name = self.account.sip.tls_name or proxy.host
        elif self.account.sip.always_use_my_proxy:
            uri = SIPURI(host=self.account.id.domain)
            tls_name = self.account.sip.tls_name or self.account.id.domain
        else:
            uri = target_uri

        return uri, tls_name

    @objc.python_method
    def route_cache_key(self, target_uri):
        uri, tls_name = self.lookup_inputs(target_uri)
        settings = SIPSimpleSettings()
        return (str(self.account.id), str(uri), str(tls_name),
                tuple(str(t) for t in settings.sip.transport_list or ()))

    @objc.python_method
    @run_in_green_thread
    def lookup_dns(self, target_uri):
        self.log_info("Lookup DNS for %s" % target_uri)

        settings = SIPSimpleSettings()
        lookup = DNSLookup()
        self.notification_center.add_observer(self, sender=lookup)

        uri, tls_name = self.lookup_inputs(target_uri)
        self.log_info("Starting DNS lookup for %s (tls_name=%s)" % (uri, tls_name))
        self.route_lookups[lookup] = self.route_cache_key(target_uri)
        lookup.lookup_sip_proxy(uri, settings.sip.transport_list, tls_name=tls_name)

    @objc.python_method
    def _lookup_is_stale(self, key):
        """The conversation moved while its route was being looked up: the
        answer is for an address or account it is no longer on."""
        return key is not None and key != self.route_cache_key(self.target_uri)

    @objc.python_method
    def _NH_DNSLookupDidFail(self, lookup, data):
        self.notification_center.remove_observer(self, sender=lookup)
        if self._lookup_is_stale(self.route_lookups.pop(lookup, None)):
            return
        self.dns_lookup_in_progress = False
        message = "DNS lookup for %s failed" % self.target_uri.host.decode()
        self.log_info(message)
        self.setRoutesFailed(message)

    @objc.python_method
    def _NH_DNSLookupDidSucceed(self, lookup, data):
        self.notification_center.remove_observer(self, sender=lookup)
        key = self.route_lookups.pop(lookup, None)
        if self._lookup_is_stale(key):
            SMSWindowManager.SMSWindowManager().storeRoutes(key, data.result)
            return
        self.dns_lookup_in_progress = False
        result_text = ', '.join(('%s:%s (%s)' % (result.address, result.port, result.transport.upper()) for result in data.result))
        self.log_info("DNS lookup for %s succeeded: %s" % (self.target_uri.host.decode(), result_text))
        try:
            SMSWindowManager.SMSWindowManager().storeRoutes(self.route_cache_key(self.target_uri), data.result)
        except Exception as e:
            self.log_error('Cannot cache route: %s' % e)
        self.setRoutesResolved(data.result)

    @objc.python_method
    @run_in_gui_thread
    def setRoutesResolved(self, routes):
        # Symmetrical with setRoutesFailed, which has always cleared this.
        # The lookup is over either way, and the Bonjour branch reaches here
        # without going through the DNS callback that clears it on the SIP
        # path -- so a neighbour resolved once could never be resolved
        # again, which matters because a neighbour changing address or
        # transport is routine and each change needs a fresh lookup.
        self.dns_lookup_in_progress = False
        self.routes = routes
        # Cleared so the next stretch without a route logs its reason again
        # instead of being deduped against a failure we have since recovered
        # from.
        self.last_route_failure_reason = None
        
        if self.routes[0] and self.routes[0] != self.last_route:
            self.last_route = self.routes[0]
            self.log_info('Using route %s' % self.last_route)

        if not self.last_route:
            return

        self.start_queue()
        self.resend_pending()
        self.resend_pending_transfers()

        if not self.encryption.active and self.otr_enabled:
            self.startEncryption()

    @objc.python_method
    @run_in_green_thread
    def resend_message(self, msgid):
        """Send a failed outgoing message again, at the user's request.

        Under its own id and its original moment: the bubble it is already
        drawn as is the one that turns into a clock and then a tick, and a
        far end that did get it after all sees the same id twice and keeps
        one.
        """
        msgid = str(msgid)
        try:
            rows, _replies, _related = self.history.message_details(msgid)
        except Exception as e:
            self.log_error('Cannot read message %s to resend it: %s' % (msgid, e))
            return
        row = next((row for row in rows if row.direction == 'outgoing'), None)
        if row is None:
            self.log_error('Cannot resend message %s: no outgoing row for it' % msgid)
            return
        self._requeue_for_resend(msgid, row.body, row.content_type, row.time, row.remote_uri, row.encryption)

    @objc.python_method
    @run_in_gui_thread
    def _requeue_for_resend(self, msgid, body, content_type, when, peer_uri=None, encryption=''):
        if content_type == FILE_TRANSFER_CONTENT_TYPE:
            self._resendTransfer(msgid, body)
            return
        existing = self.messages.get(msgid)
        if existing is not None and (existing.queued or existing.pjsip_id):
            self.log_info('Message %s is already on its way' % msgid)
            return
        timestamp = getattr(existing, 'timestamp', None)
        if timestamp is None:
            try:
                timestamp = ISOTimestamp(when)
            except Exception:
                timestamp = ISOTimestamp.now()
        recipient = ChatIdentity(self._peer_uri(peer_uri), self.display_name)
        if recipient.uri is self.target_uri:
            encryption = 'verified' if self.pgp_encrypted else ''
        info = MessageInfo(msgid, sender=self.account, recipient=recipient, timestamp=timestamp,
                           content=body or '', content_type=content_type or 'text/plain',
                           status=MSG_STATE_FAILED_LOCAL, encryption=encryption or '')
        self.messages[msgid] = info
        self.log_info('Resending message %s on request' % msgid)
        self.update_message_status(msgid, 'queued')
        info.status = 'queued'
        info.queued = True
        self.outgoing_queue.put(info)
        if self.last_route:
            self.start_queue()
        elif not self.dns_lookup_in_progress:
            self.lookup_destination(self.target_uri)

    @objc.python_method
    def _resendTransfer(self, msgid, body):
        """Send again, under its own transfer id, a file of ours that did not get there.

        From the copy filed when it was sent (FileTransferCache.store), never from the
        user's original. The envelope goes back to the plain file first: an encrypted
        transfer is encrypted again by _uploadTransfer, from the plain copy.
        """
        from FileTransferCache import FileTransferCache, display_name, envelope
        try:
            meta = dict(envelope(body) or {})
        except Exception as e:
            self.log_error('Cannot read the stored transfer %s: %s' % (msgid, e))
            return
        if not meta:
            self.log_error('Cannot resend %s: no transfer envelope' % msgid)
            return
        meta['transfer_id'] = msgid
        cache = FileTransferCache()
        if cache.is_uploading(meta) or msgid in (self.msrp_transfers or {}).values():
            self.log_info('File %s is already on its way' % msgid)
            return
        name = display_name(meta)
        stored = (cache.local_file(meta, self.local_uri, self.remote_uri)
                  or cache.local_file(meta, self.local_uri, self.conversation_peer_uri())
                  or cache.local_file(meta, self.local_uri, address_of(self._receiver_uri(meta))))
        if stored is None:
            self.log_error('Cannot resend %s (%s): its copy is no longer here' % (msgid, name))
            self.chatViewController.showSystemMessage(
                NSLocalizedString("Cannot send %s again: the file is no longer here", "Label") % name,
                ISOTimestamp.now(), is_error=True)
            return
        meta['filename'] = name
        meta.pop('encrypted', None)
        url = str(meta.get('url') or '')
        if url.endswith('.asc'):
            meta['url'] = url[:-4]
        try:
            meta['filesize'] = os.path.getsize(stored)
        except OSError:
            pass
        timestamp = None
        try:
            rows, _replies, _related = self.history.message_details(msgid)
            row = next((row for row in rows if row.direction == 'outgoing'), None)
            timestamp = ISOTimestamp(row.time) if row is not None and row.time else None
        except Exception:
            timestamp = None
        timestamp = timestamp or ISOTimestamp.now()

        if meta.get('url'):
            self.log_info('Uploading %s (%s) again, asked for' % (name, msgid))
            self.update_message_status(msgid, MSG_STATE_SENDING)
            self.chatViewController.attachLocalMedia(msgid, stored)
            self._uploadTransfer(meta, stored, timestamp)
            return
        # MSRP: offered to the other party again, or held until the neighbour is back
        if not self.bonjourNeighbourIsOnline():
            self.log_info('File %s waits for Bonjour neighbour %s' % (msgid, self.instance_id))
            self.pending_transfers[msgid] = (meta, stored)
            self.update_message_status(msgid, MSG_STATE_FAILED_LOCAL)
            return
        if self._startTransfer(msgid, stored, name):
            self.update_message_status(msgid, MSG_STATE_SENDING)
            self.chatViewController.setTransferProgress(msgid, 0.0)

    @objc.python_method
    def send_again(self, path):
        """A file of ours sent again as a new message, under a new transfer id: the
        server and the other party may already hold the old one, and a second upload
        under it could be taken as a duplicate."""
        if not path or not os.path.isfile(path):
            self.log_error('Cannot send %s again: it is no longer here' % path)
            return None
        self.log_info('Sending %s again as a new message, asked for' % os.path.basename(path))
        return self.sendFile(path)

    @objc.python_method
    def resend_pending(self):
        """Put back on the queue whatever a dead route left behind.

        The route coming back is the event that unblocks these messages.
        Leaving it to the heartbeat costs another ten seconds in the good
        case, and in the bad case -- a heartbeat that is not running --
        the message sits with its pending clock until the user notices and
        sends it again by hand.

        The same `queued` guard the heartbeat uses, for the same reason: a
        message already on the paused queue must not be handed to it twice.
        """
        for message in list(self.messages.values()):
            if message.status != MSG_STATE_FAILED_LOCAL:
                continue

            if message.pjsip_id or message.queued:
                continue

            if message.content_type in (IsComposingDocument.content_type, IMDNDocument.content_type):
                continue

            # A message the server itself refused a moment ago waits its
            # turn: the route coming back says nothing about the server, and
            # resending on every re-resolve is what made one 500 a storm.
            if hasattr(message, 'retry_due') and not message.retry_due():
                continue

            self.log_info('Resending message %s' % message.id)
            message.queued = True
            self.outgoing_queue.put(message)

    @objc.python_method
    def bonjourNeighbourIsOnline(self):
        """Whether this conversation's neighbour is discoverable right now.

        online_only, so a row restored from history -- which is in the
        contact list but is not on the network -- does not count as the
        neighbour being back.
        """
        if self.account is not BonjourAccount():
            return True
        try:
            return NSApp.delegate().contactsWindowController.getBonjourContact(
                self.instance_id, str(self.target_uri), online_only=True) is not None
        except Exception as e:
            self.log_debug('Cannot tell whether %s is on this network: %s'
                           % (self.instance_id, e))
            return False

    @objc.python_method
    def setRoutesFailed(self, reason):
        self.last_route = None
        self.dns_lookup_in_progress = False

        self.stop_queue()

        # Not a note in the transcript. Losing the route is our side of the
        # wire giving up -- a transport timeout, a DNS dead end, the laptop
        # off the network -- and the far end has said nothing. The messages
        # below keep their pending clock and the heartbeat resends them, so
        # a red line here would announce a failure that has not happened
        # yet and that the user is given no way to act on. The reason goes
        # to the log, where a raw PJSIP string belongs.
        # Its own dedupe field, not last_failure_reason: that one guards the
        # transcript, and borrowing it here would let a silent local failure
        # swallow the note for a later answer from the far end that happens
        # to read the same.
        if self.last_route_failure_reason != reason:
            self.log_info('Routes failed: %s' % reason)
            self.last_route_failure_reason = reason
        
        # Bonjour is not a special case here any more. It used to be marked
        # FAILED -- terminal, red, and dropped from self.messages -- so a
        # message to a neighbour who had closed their laptop was lost the
        # moment it was typed, while the same message to a SIP account with
        # the server down kept its clock and went out later. A neighbour
        # coming back is the same event as a server coming back: the
        # heartbeat already has a Bonjour branch that resends these, and
        # BlinkContactsHaveChanged re-arms it the moment one is rediscovered.
        for message in self.messages.values():
            if message.content_type in (IsComposingDocument.content_type, IMDNDocument.content_type):
                continue
            if message.status == MSG_STATE_FAILED_LOCAL:
                # Already pending. Saying so again writes the same row to
                # the database, redraws the same bubble and prints the same
                # two lines -- and this runs once per lookup, which is once
                # per queued message, so N pending messages cost N squared
                # of all three every time the route is missing.
                continue
            self.log_info('Routing message %s set to status %s' % (message.id, MSG_STATE_FAILED_LOCAL))
            self.update_message_status(message.id, MSG_STATE_FAILED_LOCAL)
            message.status = MSG_STATE_FAILED_LOCAL

        if self.account is BonjourAccount():
            # Stop trying. A neighbour who is not on the network is not
            # coming back within the heartbeat -- they come back when
            # Bonjour discovers them, and that posts BlinkContactsHaveChanged,
            # which is what turns this flag on again. Without it every tick
            # re-queued every pending message and re-ran a lookup that
            # cannot succeed, which is the retry storm in the log.
            #
            # Nothing is lost by stopping: the messages keep their pending
            # clock and their place in self.messages, and the heartbeat
            # picks them up the moment the flag comes back.
            if self.bonjour_lookup_enabled:
                self.log_info('Bonjour neighbour %s is offline' % self.instance_id)
            self.bonjour_lookup_enabled = False

    @objc.python_method
    def start_queue(self):
        if self.started:
            if self.paused:
                self.outgoing_queue.unpause()
                if len(self.outgoing_queue.queue.queue) > 0:
                    self.log_debug('Sendind queue resumed with %d messages' % len(self.outgoing_queue.queue.queue))
                self.paused = False
        else:
            self.started = True
            try:
                self.outgoing_queue.start()
                self.log_debug('Sending queue started')
            except RuntimeError:
                pass
        
    @objc.python_method
    def stop_queue(self):
        if self.paused:
            return

        self.log_debug('Sending queue paused with %d messages' % len(self.outgoing_queue.queue.queue))
        self.paused = True
        self.outgoing_queue.pause()
        # work around for the queue that still runs on next tick
        self.outgoing_queue.put(None)

    @objc.python_method
    def showOTRVerification(self, question=None, remote=False):
        """Open the identity-verification window for this conversation.

        The menu item used to log "Show OTR window" and do nothing: the
        window was only ever built by the MSRP chat controller, so there
        was nothing here to show.
        """
        if not self.encryption.active:
            self.log_info('Not verifying: OTR is not active for this conversation')
            return
        try:
            if self.otr_verification_window is None:
                self.otr_verification_window = ChatOtrSmp(OTRVerificationHost(self))
            self.otr_verification_window.show(question=question, remote=remote)
        except Exception as e:
            self.log_error('Cannot show the OTR verification window: %s' % e)

    @objc.python_method
    def _NH_ChatStreamSMPVerificationDidStart(self, stream, data):
        """The other side asked to verify: answer in the same window."""
        self.log_info('OTR SMP verification requested by %s' % self.remote_uri)
        self.showOTRVerification(question=getattr(data, 'question', None), remote=True)

    @objc.python_method
    def _NH_ChatStreamSMPVerificationDidNotStart(self, stream, data):
        self.log_info('OTR SMP verification did not start: %s' % data.reason)
        if self.otr_verification_window is not None:
            self.otr_verification_window.handle_remote_response()

    @objc.python_method
    def _NH_ChatStreamSMPVerificationDidEnd(self, stream, data):
        self.log_info('OTR SMP verification ended')
        if self.otr_verification_window is None:
            return
        try:
            from sipsimple.streams.msrp.chat import SMPStatus
            if data.status is SMPStatus.Success:
                self.otr_verification_window.handle_remote_response(data.same_secrets)
            else:
                self.otr_verification_window.handle_remote_response()
        except Exception as e:
            self.log_error('Cannot settle the OTR verification: %s' % e)

    @objc.python_method
    def _isOTRMessage(self, message):
        """Whether this message is going out under an OTR session.

        The content types that are pure signalling -- receipts, typing
        notices, key lookups -- are not part of the OTR conversation and
        are left alone: they carry nothing worth withholding, and the
        journal is what makes read state work across devices.
        """
        try:
            if not self.encryption.active:
                return False
        except Exception:
            return False
        return message.content_type not in CONTROL_CONTENT_TYPES

    @objc.python_method
    def announce_conversation_read(self):
        """Tell this account's other devices that I have read this chat.

        Sent to the server API, which replicates it back out as
        application/sylk-conversation-read -- the very marker this client
        acts on when a phone reads a conversation first. Without it the
        traffic is one-way: the desktop honours everyone else's reads and
        announces none of its own.

        The payload is JSON. It was a bare address here for a while, on the
        assumption that it matched sylk-api-message-remove, which sends a
        bare message id -- the server answered every one of them with
        "Can't process conversation read, parsing error Expecting value:
        line 1 column 1", which is json.loads() being handed an address.
        Note this is the shape the API takes; what comes BACK through the
        journal is a bare URI, which is why the reader accepts both.
        """
        if self.account is BonjourAccount():
            return                      # no server, and no other devices
        if not self.account.sms.enable_replication:
            return
        # device_id lets the copy the server fans back to this device be
        # told apart from the same marker sent by another of our devices.
        payload = json.dumps({'contact': self.remote_uri, 'device_id': this_device_id()})
        self.log_info('Announcing that the conversation with %s was read: %s'
                      % (self.remote_uri, payload))
        # Addressed to our own account, like the conversation remove: the
        # server API only reads the From header and the body, and a request
        # addressed to the peer was also delivered to the peer's devices.
        manager = SMSWindowManager.SMSWindowManager()
        manager.noteOwnConversationRead(self.remote_uri)
        # read here while a first sync is running: what it inserts later is read too
        manager.noteSnapshotRead(self.account, self.remote_uri)
        manager.sendMessage(self.account, payload, 'application/sylk-api-conversation-read')

    @objc.python_method
    def not_read_queue_start(self):
        not_read_messages = len(self.not_read_queue.queue.queue)

        if self.not_read_queue_started:
            if self.not_read_queue_paused:
                if len(self.not_read_queue.queue.queue):
                    self.log_debug('Display notifications queue resumed with %d pending messages' % not_read_messages)
                else:
                    self.log_debug('Display notifications queue resumed')
                
                self.not_read_queue.unpause()
                self.not_read_queue_paused = False
        else:
            try:
                self.not_read_queue.start()
                self.not_read_queue_started = True
            except RuntimeError as e:
                pass
            # Stopped before it was ever started -- the conversation was
            # deselected, or the window resigned key, before it was first
            # read -- leaves the queue paused, and starting it does not undo
            # that: every display notification waited until the next time
            # the conversation lost and regained visibility, so with the
            # pane open on a conversation only the delivery receipts went out.
            if self.not_read_queue_paused:
                pending = len(self.not_read_queue.queue.queue)
                self.not_read_queue.unpause()
                self.not_read_queue_paused = False
                self.log_debug('Display notifications queue started after a pause with %d pending messages' % pending)

    @objc.python_method
    def not_read_queue_stop(self):
        # EventQueue.pause() counts: every pause needs its own unpause. This is
        # called on every visibility change that leaves the conversation off
        # screen (another conversation selected, the window resigning key,
        # the pane closing), often several times in a row, while
        # not_read_queue_start unpauses once -- so after a few of them the
        # queue never ran again and no display notification went out, only
        # the delivery ones (sent directly, not through this queue).
        if self.not_read_queue_paused:
            return
        if len(self.not_read_queue.queue.queue):
            self.log_debug('Display notifications queue paused with %d messages' % len(self.not_read_queue.queue.queue))
        else:
            self.log_debug('Display notifications queue paused')

        self.not_read_queue_paused = True
        self.not_read_queue.pause()
        # work around for the queue that still runs on next tick
        self.not_read_queue.put(None)

    @objc.python_method
    def is_renderable(self, message):
        if isinstance(message, OTRInternalMessage):
            return False
            
        if message.content_type in (IsComposingDocument.content_type, IMDNDocument.content_type, 'text/pgp-public-key', 'text/pgp-private-key', 'application/sylk-api-pgp-key-lookup', 'application/sylk-api-message-remove', 'application/sylk-api-conversation-read', 'application/sylk-api-conversation-remove', 'application/sylk-conversation-read', 'application/sylk-conversation-remove', 'application/sylk-message-remove', 'application/sylk-addressbook-update', 'application/sylk-data-export', 'application/sylk-storage-changed'):
            return False

        if message.content_type == LEGACY_LOCATION_CONTENT_TYPE:
            # Blink only ever SENDS one flavour of this: the reply link,
            # which is a note about another message rather than a message.
            # It must not become a bubble and must not request a receipt.
            return False

        if message.content_type == LOCATION_CONTENT_TYPE:
            # A location payload is drawn, but not by the text path -- it
            # is a map bubble or a lifecycle breadcrumb, and showMessage
            # would render its envelope as a wall of JSON. send_location
            # hands it to _receive_location_message instead, which is the
            # same renderer an incoming one goes through.
            #
            # Saying "not renderable" here also switches off three things
            # that would each break the message on the wire: OTR framing,
            # whole-body PGP encryption (the envelope has its own rules --
            # only the coordinates are ever encrypted, and a peer given an
            # armoured body under this content type cannot parse it at
            # all), and the IMDN receipt request, which is for things a
            # person reads.
            return False

        return True

    @objc.python_method
    def _send_message(self, message):
        # called by event queue
        if message is None:
            return

        # Out of the queue now, whichever way this attempt ends.
        message.queued = False

        if message.content_type == IsComposingDocument.content_type:
            if ISOTimestamp.now() - message.timestamp > datetime.timedelta(seconds=30):
                return
    
        pgp_encrypted = False

        if (not self.last_route):
            reason = 'No routes found'
            self.log_info("%s message %s for %s sent failed: %s" % (message.content_type, message.id, message.recipient, reason))

            if self.is_renderable(message):
                status = MSG_STATE_FAILED_LOCAL
                self.update_message_status(message.id, status)
                message.status = status
                message.pjsip_id = None
                self.messages[message.id] = message

            # Silent for the same reason setRoutesFailed is: the message is
            # queued, not lost, and the clock on the bubble already says so.
            return

        destination = self._destination_of(message)
        # Written to an address this conversation has moved away from since:
        # its own route and key, and never the OTR session, which is with the
        # current address.
        elsewhere = destination is not self.target_uri and not same_address(destination, self.target_uri)
        route = self.last_route
        if elsewhere:
            route = self._route_to(destination)
            if route is None:
                message.queued = True
                self._resolve_and_requeue(message, destination)
                return

        if self.is_renderable(message) and elsewhere:
            self.sent_readable_messages.add(message.id)
            content = message.content
        elif self.is_renderable(message):
            self.sent_readable_messages.add(message.id)

            try:
                content = self.encryption.otr_session.handle_output(message.content, message.content_type)
            except OTRError as e:
                if 'has ended the private conversation' in str(e):
                    self.log_info('Encryption has been disabled by remote party, please resend the message again')
                    self.chatViewController.showSystemMessage("Recipient ended OTR encryption", ISOTimestamp.now(), is_error=True)
                    self.stopEncryption()
                else:
                    self.log_info('Failed to encrypt outgoing message: %s' % str(e))
                return
            except OTRFinishedError:
                self.log_info('Encryption has been disabled by remote party, please resend the message again')
                self.chatViewController.showSystemMessage("Recipient ended OTR encryption, you must resend the message again", ISOTimestamp.now(), is_error=True)
                self.stopEncryption()
                return

            if self.encryption.active and not content.startswith(b'?OTR:'):
                self.chatViewController.showSystemMessage("Recipient stopped OTR encryption", ISOTimestamp.now(), is_error=True)
                self.stopEncryption()
                if message.content_type not in (IsComposingDocument.content_type, IMDNDocument.content_type):
                    status = MSG_STATE_FAILED_LOCAL
                    self.update_message_status(message.id, status)
                    message.status = status
                return None
        else:
            content = message.content
            
        timeout = 10 if message.content_type != IsComposingDocument.content_type else 30
        imdn_id = ''
        imdn_status = ''

        can_use_cpim = message.content_type not in ('application/sylk-api-pgp-key-lookup', 'application/sylk-api-token', 'text/pgp-public-key', 'application/sylk-api-message-remove', 'application/sylk-api-conversation-remove', 'application/sylk-api-conversation-read')
        
        additional_sip_headers = []

        # An OTR message must not be journalled. SylkServer stores every
        # message it relays so that a new device can replay the
        # conversation -- but an OTR ciphertext is bound to the session
        # that produced it, and no other device holds that session. A
        # replayed OTR message is an undecryptable blob for ever, and it
        # would also mean the server holding ciphertext for a conversation
        # whose whole point is that it holds nothing.
        #
        # X-Sylk-Skip-Journal is what turns storage off, on both sides of
        # the relay: sip_handlers.py checks for the header's PRESENCE, not
        # its value, before storing for either the originator or the
        # recipient. The server sends 'yes' when it sets the header itself,
        # so this matches it.
        if self._isOTRMessage(message):
            additional_sip_headers.append(Header('X-Sylk-Skip-Journal', 'yes'))
            self.log_info('Sending %s message %s without journalling it (OTR)'
                          % (message.content_type, message.id))

        if self.account.sms.enable_cpim and can_use_cpim:
            additional_cpim_headers = []

            if self.account.sms.enable_imdn:
                ns = CPIMNamespace('urn:ietf:params:imdn', 'imdn')
                if message.content_type == IMDNDocument.content_type:
                    # respond to IMDN requests
                    additional_cpim_headers = [CPIMHeader('Message-ID', ns, str(uuid.uuid4()))]
                    additional_cpim_headers.append(CPIMHeader('Disposition-Notification', ns, 'positive-delivery'))
                    try:
                        document = IMDNDocument.parse(message.content)
                    except ParserError as e:
                        self.log_error('Failed to parse IMDN payload for %s: %s' % (message.id, str(e)))
                    else:
                        imdn_id = document.message_id.value
                        imdn_status = document.notification.status.__str__()

                elif self.is_renderable(message):
                    # request IMDN
                    additional_cpim_headers = [CPIMHeader('Message-ID', ns, message.id)]
                    additional_cpim_headers.append(CPIMHeader('Disposition-Notification', ns, 'positive-delivery, display'))

            peer_key = self.public_key_for(destination) if self.is_renderable(message) else None
            # written as encrypted, but nothing to encrypt it with: held below
            key_is_gone = elsewhere and bool(message.encryption) and peer_key is None
            if ((peer_key or key_is_gone) and (self.account.sms.enable_pgp or key_is_gone)
                    and (elsewhere or not self.encryption.active) and self.is_renderable(message)):
                try:
                    if key_is_gone:
                        raise ValueError('no public key for %s' % address_of(destination))
                    pgp_message = pgpy.PGPMessage.new(content)
                    cipher = pgpy.constants.SymmetricKeyAlgorithm.AES256
                    if self.my_public_key:
                        sessionkey = cipher.gen_key()
                        encrypted_content = peer_key.encrypt(pgp_message, cipher=cipher, sessionkey=sessionkey)
                        encrypted_content = self.my_public_key.encrypt(encrypted_content, cipher=cipher, sessionkey=sessionkey)
                        del sessionkey
                    else:
                        encrypted_content = peer_key.encrypt(pgp_message, cipher=cipher)

                    content = str(encrypted_content).encode()
                    if not self.pgp_encrypted and not elsewhere:
                        self.notification_center.post_notification('PGPEncryptionStateChanged', sender=self)
                        self.pgp_encrypted = True
                except Exception as e:
                    # Held, never sent in the clear. The keys were checked
                    # when they were loaded, so this is a bug, and a bug is
                    # no reason to put words meant to be private on the wire.
                    import traceback
                    self.log_error('Failed to encrypt message %s, not sending it: %s'
                                   % (message.id, traceback.format_exc()))
                    failure = 'Encryption failed: %s: %s' % (e.__class__.__name__, e)
                    message.status = MSG_STATE_FAILED
                    message.failure_reason = failure
                    message.pjsip_id = None
                    self.messages.pop(message.id, None)
                    self.update_message_status(message.id, MSG_STATE_FAILED, failure_reason=failure)
                    try:
                        self.chatViewController.showSystemMessage(
                            NSLocalizedString("Message not sent: it could not be encrypted", "Label"),
                            ISOTimestamp.now(), True)
                    except Exception:
                        pass
                    return
                else:
                    #self.log_info('Message %s encrypted using PGP' % message.id)
                    pgp_encrypted = True

            payload = CPIMPayload(content,
                                  message.content_type,
                                  charset='utf-8',
                                  sender=ChatIdentity(self.account.uri, self.account.display_name),
                                  recipients=[ChatIdentity(destination, None)],
                                  timestamp=message.timestamp,
                                  additional_headers=additional_cpim_headers)

            payload, content_type = payload.encode()
        else:
            payload = content
            content_type = message.content_type

        from_uri = self.account.uri

        if self.account is BonjourAccount():
            settings = SIPSimpleSettings()
            from_uri.parameters['instance_id'] = settings.instance_id

        message_request = Message(FromHeader(from_uri, self.account.display_name),
                                  ToHeader(destination),
                                  RouteHeader(route.uri),
                                  content_type,
                                  payload,
                                  credentials=self.account.credentials,
                                  extra_headers=additional_sip_headers)

        self.notification_center.add_observer(self, sender=message_request)
        message.imdn_id = imdn_id if message.content_type == IMDNDocument.content_type else message.id
        message.imdn_status = imdn_status  if message.content_type == IMDNDocument.content_type else message.status
        message.status = MSG_STATE_SENDING
        message.call_id = message_request._request.call_id.decode()
        message.pjsip_id = str(message_request)

        self.messages[message.id] = message
        self.log_debug('PJSIP will send %s message %s' % (message.content_type, message.id))
        message_request.send(timeout)

    @objc.python_method
    def _NH_SIPMessageDidSucceed(self, sender, data):
        self.notification_center.discard_observer(self, sender=sender)

        self.last_failure_reason = None
    
        try:
            call_id = data.headers['Call-ID'].body
            user_agent = data.headers.get('User-Agent', Null).body
            client = data.headers.get('Client', Null).body
            server = data.headers.get('Server', Null).body
            entity = user_agent or server or client

            try:
                message = next(message for message in self.messages.values() if message.call_id == call_id)
            except StopIteration:
                return
            else:
                self.log_info("Message %s %s sent to %s (%s)" % (message.content_type, message.id, entity, data.code))

                if not self.is_renderable(message):
                    if message.content_type == 'text/pgp-public-key':
                        sent_to = self._destination_of(message)
                        self.public_key_sent_to.add(address_of(sent_to).lower())
                        if same_address(sent_to, self.target_uri):
                            self.public_key_sent = True

                    if message.content_type == IMDNDocument.content_type:
                        self.update_message_status(message.imdn_id, message.imdn_status, direction='incoming')

                    if message.content_type in ('application/sylk-message-remove', 'application/sylk-conversation-read', 'application/sylk-conversation-remove',
                                                LEGACY_LOCATION_CONTENT_TYPE):
                        self.update_message_status(message.id, MSG_STATE_SENT)
                        self.playOutgoingSound()

                else:
                    self.update_message_status(message.id, MSG_STATE_SENT)

                try:
                    message = self.messages.pop(message.id)
                except KeyError:
                    pass
    
        except Exception as e:
            import traceback
            self.log_info(traceback.format_exc())

    @objc.python_method
    def _NH_SIPMessageDidFail(self, sender, data):
        self.notification_center.discard_observer(self, sender=sender)

        try:
            if data.code == 202:
                self._NH_SIPMessageDidSucceed(sender, data)
                return

            reason = data.reason.decode() if isinstance(data.reason, bytes) else data.reason
            reason += ' (%s)' % data.code

            if hasattr(data, 'headers'):
                call_id = data.headers.get('Call-ID', Null).body
                user_agent = data.headers.get('User-Agent', Null).body
                client = data.headers.get('Client', Null).body
                server = data.headers.get('Server', Null).body
                entity = user_agent or server or client or 'remote'
            else:
                entity = 'local'
                call_id = None

            # A real answer always echoes the Call-Id we sent. Without one
            # nothing answered: PJSIP invented this failure locally -- the
            # 503 on a PJ_ETIMEDOUT is its own, not the server's -- so the
            # header block being present is not evidence of a remote party.
            # Getting this wrong marks the message failed instead of
            # failed_local, which both paints the bubble red and takes it
            # out of the resend loop.
            if not call_id:
                call_id = None
                entity = 'local'

            try:
                message = next(message for message in self.messages.values() if message.call_id == call_id or message.pjsip_id == str(sender))
            except StopIteration:
                message = None

            # Machinery failing is a log line, not an event. A key lookup for
            # an address the server has never heard of answers 404, which is
            # the correct answer to the question -- not something to report
            # as a delivery failure.
            is_control = (message is not None
                          and message.content_type in CONTROL_CONTENT_TYPES)
            describe = self.log_debug if is_control else self.log_info
            if call_id:
                describe("Message with Call Id %s sent to %s failed: %s (%s)"
                         % (call_id, entity, reason, data.code))
            else:
                describe("Message with no Call Id sent failed locally: %s (%s)"
                         % (reason, data.code))

            # Only a failure that says something about the *path* retires the
            # route. 404 says the address is wrong, 486 that they are busy --
            # the route carried those answers back perfectly well, and
            # dropping it means the next send pays for a DNS lookup to learn
            # the same thing.
            if data.code >= 500 or data.code == 0 or (data.code == 408 and entity == 'local'):
                try:
                    SMSWindowManager.SMSWindowManager().invalidateRoutes(
                        self.route_cache_key(self._destination_of(message) if message is not None else self.target_uri), 'send failed %s' % data.code)
                except Exception:
                    pass

            if message is None:
                self.log_debug('Message with Call-Id %s not found' % call_id)
                return

            # Dropped, not kept: a receipt is not resent, and one left in
            # self.messages stays MSG_STATE_SENDING forever.
            if message.content_type == IMDNDocument.content_type:
                self.log_info('IMDN %s notification for message %s failed to be sent' % (message.imdn_status, message.imdn_id))
                self.messages.pop(message.id, None)
                return

            if self.otr_negotiation_timer:
                self.otr_negotiation_timer.invalidate()
 
            self.otr_negotiation_timer = None
 
            if is_control or message.content_type == IsComposingDocument.content_type:
                self.messages.pop(message.id, None)
                return

            if message.id == 'OTR':
                self.log_info("OTR message failed")
                self.messages.pop(message.id, None)
                return

            if (data.code == 408 and entity == 'local') or data.code >= 500:
                self.setRoutesFailed(reason)

            failure = '%s from %s' % (reason, entity) if entity != 'local' else '%s (local)' % reason
            message.failure_reason = failure
            retriable = (entity != 'local' and self.account is not BonjourAccount()
                         and data.code in RETRIABLE_SEND_CODES)
            if retriable:
                message.attempts = getattr(message, 'attempts', 0) + 1
                if message.attempts >= MAX_SEND_ATTEMPTS:
                    retriable = False
                    failure = '%s, gave up after %d attempts' % (failure, message.attempts)
                    message.failure_reason = failure

            if entity == 'local' or self.account is BonjourAccount():
                message.status = MSG_STATE_FAILED_LOCAL
            elif retriable:
                # Kept pending, not failed: the far end said "not now", not
                # "no". The wait doubles each time so a server that stays
                # broken is asked a handful of times, not once per lookup.
                delay = min(SEND_RETRY_FIRST * (2 ** (message.attempts - 1)), SEND_RETRY_MAX)
                message.next_attempt = time.time() + delay
                message.status = MSG_STATE_FAILED_LOCAL
                self.log_info('Message %s will be tried again in %ds (attempt %d of %d): %s'
                              % (message.id, delay, message.attempts, MAX_SEND_ATTEMPTS, failure))
            else:
                message.status = MSG_STATE_FAILED

            if message.status == MSG_STATE_FAILED:
                try:
                    self.messages.pop(message.id)
                except KeyError:
                    pass
            else:
                message.pjsip_id = None
                self.messages[message.id] = message

            # The red line in the transcript only for a final answer: a
            # message that will be tried again has not failed yet.
            if self.last_failure_reason != reason and message.status == MSG_STATE_FAILED:
                if data.code == 480 or 'not online' in reason:
                    reason = 'User not online'

                if entity != 'local':
                    self.chatViewController.showSystemMessage(reason, ISOTimestamp.now(), True)

            self.update_message_status(message.id, message.status, failure_reason=failure)

            self.last_failure_reason = reason

        except Exception as e:
            import traceback
            self.log_info(traceback.format_exc())

    @objc.python_method
    def stopEncryption(self):
        self.notification_center.post_notification('OTREncryptionDidStop', sender=self)
        self.log_info('Stopping OTR...')
        self.encryption.stop()
    
    def textView_doCommandBySelector_(self, textView, selector):
        if self.chatViewController.inputText != textView:
            return False

        if selector == "cancelOperation:":
            # Both, in order: only one can be active, and a single Escape
            # should leave whichever it is.
            return self.cancel_editing_message() or self.cancel_reply()

        if selector == "insertNewline:":
            content = str(textView.string())

            # Asked before anything at all goes out, and before the
            # composer is cleared. The key exchange below is a message
            # from this account like any other, so a conversation whose
            # account is still an open question must not reach it -- and
            # a cancelled question has to leave the typed text where the
            # user left it, not consumed by a send that did not happen.
            if content and not self.confirmOutgoingAccount():
                return True

            textView.setString_("")
            textView.didChangeText()

            self.sendMyPublicKey()

            if content:
                # Only now is a key lookup warranted: the user is really
                # talking to this address, so a 404 would mean something.
                self.requestPublicKeyIfMissing()

            editing = self.editing_message_id
            edited_timestamp = self.editing_message_timestamp
            self.editing_message_id = None
            self.editing_message_timestamp = None
            if editing is not None:
                self.showEditingHint(False)
                # Delete first: the original has to be gone for both parties
                # before the replacement lands, or a peer that processes them
                # out of order keeps both.
                self.delete_message(editing)
                if not content:
                    self.log_info('Edited message %s emptied, deleted instead' % editing)

            replying_to = self.replying_to_id
            if replying_to is not None:
                self.replying_to_id = None
                self.replying_to_sender = None
                self.replying_to_text = None
                self.showReplyHint(False)

            if content:
                reply_id = self.sendMessage(content, timestamp=edited_timestamp,
                                            reply_to=replying_to)
                if replying_to is not None and reply_id is None:
                    self.log_error('Reply to %s went out unlinked' % replying_to)

            self.chatViewController.resetTyping()

            return True

        return False

    def playOutgoingSound(self):
        recipient = ChatIdentity(self.target_uri, self.display_name)
        self.notification_center.post_notification('ChatViewControllerDidDisplayMessage', sender=self, data=NotificationData(direction='outgoing', history_entry=False, is_replication_message=False, status=MSG_STATE_SENT,  remote_party=format_identity_to_string(recipient, format='full'), local_party=format_identity_to_string(self.account) if self.account is not BonjourAccount() else 'bonjour@local', check_contact=True))

    def textDidChange_(self, notif):
        if self.editing_message_id is not None or self.replying_to_id is not None:
            # keep the hint up while the user works: the banner is the only
            # thing saying which message this is going to answer, and a
            # character count would quietly replace it on the first keystroke
            return
        chars_left = MAX_MESSAGE_LENGTH - self.chatViewController.inputText.textStorage().length()
        self.splitView.setText_(NSLocalizedString("%i chars left", "Label") % chars_left)

    @objc.python_method
    @run_in_gui_thread
    def startLoadingSpinner(self, reason, note=None):
        """Spin, say why, and arm the watchdog that will end it.

        Every start goes through here so that a spinner on screen can be
        matched against a line in the log: what asked for it, when, and --
        on the stop line -- what ended it. A spinner is the only thing an
        empty conversation shows, and until this was written the log said
        nothing about it at all.
        """
        try:
            if note is not None:
                self.chatViewController.loadingTextIndicator.setStringValue_(note)
            self.chatViewController.loadingProgressIndicator.startAnimation_(None)
        except AttributeError:
            return                      # a renderer with no spinner
        self.loading_started = time.time()
        self.loading_reason = reason
        self.log_info('Loading spinner started: %s' % reason)
        self.armLoadingWatchdog()

    @objc.python_method
    @run_in_gui_thread
    def stopLoadingSpinner(self, reason, note=""):
        """End the spinner and say what ended it.

        The reason is the whole point of the line: a page that came back,
        a query that failed, or the watchdog deciding neither is going to
        happen. Which of the three it was is not otherwise recoverable
        from the log.
        """
        self.cancelLoadingWatchdog()
        started = self.loading_started
        if started is None:
            # Not spinning. Says which answer arrived after the spinner had
            # already been called off, which is the interesting case once a
            # watchdog exists -- and the note still has to be written, or
            # the watchdog's "still loading" sentence outlives the page it
            # was waiting for.
            try:
                self.chatViewController.loadingTextIndicator.setStringValue_(note)
            except AttributeError:
                pass
            self.log_info('Loading spinner was already stopped: %s' % reason)
            return
        self.loading_started = None
        self.loading_reason = None
        try:
            self.chatViewController.loadingProgressIndicator.stopAnimation_(None)
            self.chatViewController.loadingTextIndicator.setStringValue_(note)
        except AttributeError:
            pass
        self.log_info('Loading spinner stopped after %.2fs: %s'
                      % (time.time() - started, reason))

    @objc.python_method
    def armLoadingWatchdog(self):
        self.cancelLoadingWatchdog()
        self.loading_watchdog = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            self.LOADING_WATCHDOG_SECONDS, self, "loadingWatchdogTimer:", None, False)

    @objc.python_method
    def cancelLoadingWatchdog(self):
        if self.loading_watchdog is not None:
            self.loading_watchdog.invalidate()
            self.loading_watchdog = None

    def loadingWatchdogTimer_(self, timer):
        """The page has not come back. Stop spinning and say so.

        The query is not cancelled -- it cannot be, it is parked on the
        single db thread behind whatever is in front of it -- and if it
        does land later the transcript still draws. This only ends the
        part the user is looking at, and leaves a sentence in its place
        rather than a spinner that says nothing for as long as it runs.
        """
        self.loading_watchdog = None
        self.stopLoadingSpinner(
            'watchdog timer after %.0fs; the history page has not come back'
            % self.LOADING_WATCHDOG_SECONDS,
            note=NSLocalizedString("Messages are still loading...", "Label"))

    @objc.python_method
    def getContentView(self):
        return self.chatViewController.view

    def chatView_becameIdle_(self, chatView, last_active):
        if self.enableIsComposing and host.default_ip:
            content = IsComposingMessage(state=State("idle"), refresh=Refresh(60), last_active=LastActive(last_active or ISOTimestamp.now()), content_type=ContentType('text')).toxml()
            self.sendMessage(content, IsComposingDocument.content_type)

    def chatView_becameActive_(self, chatView, last_active):
        # First keystroke: warm the route so the first send is instant. A hit
        # on the shared cache costs nothing.
        if not self.last_route and not self.dns_lookup_in_progress:
            self.lookup_destination(self.target_uri)

        if self.enableIsComposing and host.default_ip:
            content = IsComposingMessage(state=State("active"), refresh=Refresh(60), last_active=LastActive(last_active or ISOTimestamp.now()), content_type=ContentType('text')).toxml()
            self.sendMessage(content, IsComposingDocument.content_type)

    def chatViewDidLoad_(self, chatView):
         load_trace_mark(self.trace_key, 'view ready')
         # The view loading is not the user opening the conversation. A
         # conversation reopened in the background to retry unsent messages
         # (ContactWindowController, ten seconds after launch) builds its view
         # too, and replaying there costs a full history page, every image
         # decoded and a video poster generated -- for something nobody is
         # looking at, on the launch path, where it is most expensive.
         #
         # Deferred until something actually shows it: presentViewer for a
         # window, selectViewer for the messages pane. Both call
         # replayHistoryIfNeeded.
         self.history_replay_pending = True
         self.replayHistoryIfNeeded()

    @objc.python_method
    def replayHistoryIfNeeded(self):
        """Replay the history once, when the conversation is first shown."""
        if not getattr(self, 'history_replay_pending', False):
            return
        import SMSWindowManager as _SMSWindowManager
        try:
            shown = _SMSWindowManager.SMSWindowManager().windowForViewer(self) is not None
        except Exception:
            shown = True        # cannot tell: behave as before rather than show an empty pane
        if not shown:
            self.log_debug('History replay deferred: nothing is showing this conversation yet')
            return
        self.history_replay_pending = False
        self.startLoadingSpinner('conversation opened',
                                 NSLocalizedString("Loading previous messages...", "Label"))
        self.replay_history()

    @objc.python_method
    def scroll_back_in_time(self):
         # The renderer has already started the spinner and written its own
         # scroll note by the time this is reached; this logs the start and
         # arms the watchdog over it, and leaves the note alone.
         if self.chatViewController.search_text:
             # a search shows whole days, all of them at once: nothing to page
             self._noteOlderMessagesAvailable(False)
             return
         self.startLoadingSpinner('scrolled back for older messages')
         self.replay_history()

    @objc.python_method
    def active_category(self):
        """The filter chip the transcript is showing, or None for all.

        Read off the renderer rather than held here: the segmented control
        owns it, and a second copy is one more thing to keep in step.
        """
        return getattr(self.chatViewController, 'message_filter', None)

    @objc.python_method
    def history_remote_uris(self):
        """Every address this conversation's history is filed under.

        A contact with three addresses has one conversation and three sets
        of rows, so the history queries take the whole list -- which is why
        this is worth having in one place rather than rebuilt per query.
        """
        blink_contact = None
        try:
            if self.account is BonjourAccount():
                blink_contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(self.instance_id)
                if not blink_contact:
                    blink_contact = NSApp.delegate().contactsWindowController.getBonjourContact(self.instance_id, str(self.target_uri))
            else:
                blink_contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(self.target_uri)
        except Exception:
            blink_contact = None

        if not blink_contact:
            remote_uris = [format_identity_to_string(self.target_uri, format='aor')]
        else:
            remote_uris = list(str(uri.uri) for uri in blink_contact.uris)

        # A phone number is filed under whatever spelling the dial plan
        # produced at the time, which is not the spelling the contact stores.
        # History is never rewritten, so the lookup carries the alternatives.
        # See util.pstn_uri_spellings.
        if self.account is not BonjourAccount():
            # Across every account, not just the one this conversation is
            # sitting on. A bare number has no account of its own, so the
            # conversation opens on the default one while the rows were
            # written with whichever provider placed the call and carry that
            # provider's domain.
            expanded = []
            for uri in remote_uris:
                for spelling in pstn_uri_spellings_for_accounts(uri):
                    if spelling not in expanded:
                        expanded.append(spelling)
            remote_uris = expanded

        if self.instance_id is not None and self.instance_id not in remote_uris:
            remote_uris.append(self.instance_id)

        # A Bonjour conversation whose neighbour is not on the network is
        # given a loopback address to stand in for one it cannot know --
        # here, and when a conversation is reopened from the last-messages
        # list. It is a placeholder to be parsed, not an address anybody is
        # filed under, and it was going into the query as a real one.
        remote_uris = [uri for uri in remote_uris if not is_placeholder_uri(uri)]
        return remote_uris

    @objc.python_method
    def conversation_peer_uri(self):
        """The key this conversation's rows and files are filed under.

        The peer's address, except for a Bonjour neighbour, who is filed
        under their instance id: the link-local address their machine
        answers on changes between sessions, so anything stored under it is
        lost the next time they appear. History has always done this; the
        transfer cache did not, which is why a file sent to a neighbour
        could not be found again afterwards.
        """
        if self.account is BonjourAccount() and self.instance_id:
            return self.instance_id
        return self.remote_uri

    @objc.python_method
    def display_remote_uri(self):
        """The address to SHOW for the other party.

        For a Bonjour neighbour that is the instance id, bare. Not
        remote_uri: that holds whichever link-local address their machine
        answered on -- a DHCP address and a random port that change between
        sessions and say nothing about who they are -- and for a
        conversation restored from history with the neighbour away it is a
        loopback placeholder, which is worse: an address nobody is at.

        With the computer it runs on, when we have ever met it: two
        machines of the same person carry the same name, and one person
        reinstalling gets a new instance id on the SAME computer, so
        neither half identifies a conversation on its own. This is the
        line with room for both -- the contact row says only whether they
        are here.

        No domain on it. The account pill beside this already says the
        conversation is on bonjour@local, so a bonjour.local suffix would
        repeat that in the same line and push the id towards truncation.

        The instance id is the one name for that machine that stays true,
        and it is what the conversation is filed under in the history, so
        showing it is also showing the user what they would search for.
        """
        if self.account is BonjourAccount() and self.instance_id:
            try:
                from ContactListModel import bonjour_identity
            except Exception:
                return str(self.instance_id)
            return bonjour_identity(self.instance_id)
        return str(self.remote_uri)

    @objc.python_method
    def history_local_uris(self):
        """The accounts this conversation may show messages from.

        The companion of history_remote_uris, and here for the same reason:
        every history query the transcript makes has to agree about it. A
        row is filed under the local account it went out from or came in on,
        so this is what keeps a conversation from replaying messages that
        belong to an account the user has since switched off.

        The conversation's OWN account gets no exemption. If it is the one
        being disabled the transcript comes back empty, which is the honest
        answer -- nothing can be sent from it either.

        None means the account list could not be read, and every query
        treats that as "do not filter" rather than showing nothing.
        """
        return active_account_uris()

    @objc.python_method
    @run_in_green_thread
    def load_history_date_index(self, callback):
        """Hand the caller every day this conversation has messages on.

        Runs in a green thread because get_daily_entries goes through
        block_on, which returns an empty list -- silently -- when it is
        called from anywhere else.
        """
        days = []
        try:
            rows = self.history.get_daily_entries(remote_uri=self.history_remote_uris(),
                                                  local_uri=self.history_local_uris(),
                                                  media_type=CONVERSATION_MEDIA_TYPES)
            days = sorted({str(row[0]) for row in rows if row and row[0]}, reverse=True)
        except Exception as e:
            self.log_error('Cannot read the history date index: %s' % e)
        self.log_info('History spans %d day(s) with messages' % len(days))
        self._deliver_history_date_index(callback, days)

    @objc.python_method
    @run_in_gui_thread
    def _deliver_history_date_index(self, callback, days):
        try:
            callback(days)
        except Exception as e:
            self.log_error('Cannot build the history date menu: %s' % e)

    @objc.python_method
    @run_in_gui_thread
    def jump_to_history_date(self, date_text):
        """Reopen the transcript at a chosen day.

        The transcript holds one page at a time and pages backwards, so
        jumping is a reload with the cursor moved: the page that ENDS at
        the end of the chosen day. That day is then the newest thing on
        screen and scrolling up walks back from it, exactly as it does from
        the present. Passing None goes back to the present.
        """
        cursor = None
        if date_text:
            try:
                day = datetime.datetime.strptime(str(date_text)[:10], '%Y-%m-%d')
                # the day itself is included: read up to the start of the next
                cursor = (day + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
            except ValueError:
                self.log_error('Cannot jump to %s: not a date' % date_text)
                return

        self.log_info('Jumping to history %s' % (date_text or 'present'))
        self.history_before_date = cursor
        self._restart_history(NSLocalizedString("Loading previous messages...", "Label"))

    @objc.python_method
    @run_in_gui_thread
    def reload_for_category(self, category):
        """Reopen the transcript as a page of one type of message.

        A filter used to be a view of whatever happened to be loaded: fifty
        messages came back, the ones of the wrong type were hidden, and
        picking Images out of a conversation whose last fifty messages were
        all text showed an empty grid of a conversation full of pictures.
        The filter is now what the page is fetched BY -- the last fifty
        IMAGES, and scrolling up asks for the fifty before those.

        Each change starts the window again from the newest end, because
        the cursor it pages with (oldest_timestamp) belongs to the category
        it was walked in: kept across a change it would ask for the fifty
        pictures older than a text message.
        """
        self._restart_history(NSLocalizedString("Loading messages...", "Label"))

    @objc.python_method
    def _restart_history(self, note):
        """Empty the transcript and fetch the newest page again.

        Everything reset here is per-window state that describes the page on
        screen -- which ids are drawn, which shares have their trail, which
        recordings have their waveform. A reload that kept any of it would
        skip the rows it names as already rendered and draw a page with
        holes in it.
        """
        self.oldest_timestamp = None
        self.message_count_from_history = 0
        self.msg_id_list = set()
        self.location_bubble_ids = set()
        self.location_notes = set()
        self.location_ended = {}
        self.location_tracks = {}
        self.reply_targets = {}
        self.audio_metadata = {}
        self.chatViewController.clear()
        self.chatViewController.setHandleScrolling_(True)
        self.startLoadingSpinner('transcript reloaded (%s)' % note, note)
        self.replay_history()

    @objc.python_method
    @run_in_green_thread
    def replay_history(self):
        #BlinkLogger().log_info("Replay message history for %s" % str(self.target_uri))
        try:
            replay_started = time.time()
            remote_uris = self.history_remote_uris()
            local_uris = self.history_local_uris()
            if self.chatViewController.search_text:
                self._replay_search(remote_uris, local_uris, self.chatViewController.search_text)
                return

            # How far back the newest `showHistoryEntries` BUBBLES reach. The
            # page is then fetched by time rather than by row count, so the
            # sidecar rows (waveforms, reply links, location ticks) that share
            # that span still arrive with the messages they belong to, and a
            # conversation whose recent traffic is mostly sidecars no longer
            # opens showing six messages out of a hundred fetched rows.
            category = self.active_category()
            page_start = self.history.renderable_cutoff(
                remote_uri=remote_uris, local_uri=local_uris,
                media_type=CONVERSATION_MEDIA_TYPES,
                count=self.showHistoryEntries,
                search_text=self.chatViewController.search_text,
                before_date=self.oldest_timestamp or self.history_before_date,
                exclude_related_actions=LOCATION_TICK_ACTIONS,
                category=category)
            load_trace_mark(self.trace_key, 'probe')
            probe_seconds = time.time() - replay_started
            # With a cutoff the page is bounded by TIME, and the count is only
            # a safety valve. Without one the conversation holds fewer bubbles
            # than a page, so the valve is what bounds it -- and it must stay
            # near a page, because a probe that fails for any reason lands
            # here, and a fallback that fetches ten times the page is worse
            # than never having probed at all.
            page_count = (self.showHistoryEntries * 3 if page_start is None
                          else self.showHistoryEntries * 10)
            if page_start is None:
                load_trace_note(self.trace_key, 'no cutoff')

            zoom_factor = self.chatViewController.scrolling_zoom_factor
            self.log_info('Replay history with zoom factor %s for %s on %s'
                          % (zoom_factor, ", ".join(remote_uris),
                             ", ".join(local_uris) if local_uris else
                             ('every account' if local_uris is None else 'no enabled account')))
            after_date = None

            fetch_started = time.time()
            if zoom_factor:
                period_array = {
                    1: datetime.datetime.now()-datetime.timedelta(days=2),
                    2: datetime.datetime.now()-datetime.timedelta(days=7),
                    3: datetime.datetime.now()-datetime.timedelta(days=31),
                    4: datetime.datetime.now()-datetime.timedelta(days=90),
                    5: datetime.datetime.now()-datetime.timedelta(days=180),
                    6: datetime.datetime.now()-datetime.timedelta(days=365),
                    7: datetime.datetime.now()-datetime.timedelta(days=3650)
                    }

                #after_date = period_array[zoom_factor].strftime("%Y-%m-%d")

                if zoom_factor == 1:
                    self.zoom_period_label = NSLocalizedString("Displaying messages from last day", "Label")
                elif zoom_factor == 2:
                    self.zoom_period_label = NSLocalizedString("Displaying messages from last week", "Label")
                elif zoom_factor == 3:
                    self.zoom_period_label = NSLocalizedString("Displaying messages from last month", "Label")
                elif zoom_factor == 4:
                    self.zoom_period_label = NSLocalizedString("Displaying messages from last three months", "Label")
                elif zoom_factor == 5:
                    self.zoom_period_label = NSLocalizedString("Displaying messages from last six months", "Label")
                elif zoom_factor == 6:
                    self.zoom_period_label = NSLocalizedString("Displaying messages from last year", "Label")
                elif zoom_factor == 7:
                    self.zoom_period_label = NSLocalizedString("Displaying all messages", "Label")
                    self.chatViewController.setHandleScrolling_(False)
                
                results = self.history.get_messages(remote_uri=remote_uris, local_uri=local_uris, media_type=CONVERSATION_MEDIA_TYPES, after_date=after_date or page_start, before_date=self.oldest_timestamp or self.history_before_date, count=page_count, search_text=self.chatViewController.search_text, exclude_related_actions=LOCATION_TICK_ACTIONS, category=category)
            else:
                results = self.history.get_messages(remote_uri=remote_uris, local_uri=local_uris, media_type=CONVERSATION_MEDIA_TYPES, after_date=page_start, count=page_count, search_text=self.chatViewController.search_text, exclude_related_actions=LOCATION_TICK_ACTIONS, category=category)

            page_rows = len(results)
            results = self._withRelatedRows(results, category)
            messages = [row for row in reversed(results)]
            load_trace_mark(self.trace_key, 'query')
            load_trace_note(self.trace_key, '%d rows' % len(messages))
            # What the page query answered, and what the answer cost. The
            # transcript's spinner runs until this returns, so a conversation
            # that sits spinning is explained on this line: no rows in 0.02s
            # is an empty conversation, no rows in 90s is a page that spent
            # the time queued behind other work on the single db thread --
            # and no line at all means the query has not come back yet.
            self.log_info('History page: %d row(s) in %.2fs (probe %.2fs, %d rows with '
                          'their related rows)%s'
                          % (page_rows, time.time() - fetch_started, probe_seconds,
                             len(messages),
                             '' if not category else ', filtered by %s' % category))
        except Exception as e:
            # Printed AND logged: on stderr alone this is invisible to
            # anyone reading activity.txt, and what it looks like from the
            # outside is a conversation that never finishes loading.
            import traceback
            traceback.print_exc()
            self.log_error('Cannot replay history: %s' % e)
            # The spinner belongs to the page that is no longer coming. Left
            # running it is the whole visible symptom -- a conversation that
            # never finishes loading, with no way to tell it from a slow one.
            self._noteReplayFailed(str(e))
        else:
            # Decrypt PGP messages off the GUI thread and off the reactor: in
            # the pgp-decrypt thread, waited for with block_on so SIP, the
            # journal and the other conversations go on meanwhile. The render
            # method below only consumes the pre-decrypted text. The background
            # decryption yields while a conversation is doing this.
            decrypted_bodies = {}
            if any(_is_armoured_body(message.body) for message in messages):
                from eventlib.twistedutil import block_on
                from PGPDecryptor import decrypt_in_thread, note_view_decrypt
                note_view_decrypt()
                try:
                    decrypted_bodies = block_on(decrypt_in_thread(self._decrypt_history_messages, messages)) or {}
                except Exception as e:
                    self.log_error('Cannot decrypt the history page: %s' % e)
                note_view_decrypt()
            load_trace_mark(self.trace_key, 'decrypt')
            # From here to the end of the trace the per-message buckets are
            # collected: the render loop and the layout pass that follows it.
            load_trace_buckets_to(self.trace_key)
            load_trace_note(self.trace_key, '%d encrypted' % len(decrypted_bodies))
            self.render_history_messages(messages, decrypted_bodies)

            # AFTER the page is on its way to the screen. How many messages
            # the conversation holds in total is a label -- "1 to 25 of
            # 5654" -- and counting them is a scan of every row this
            # conversation ever had. In front of the render it was a scan
            # the user waited on before seeing anything; behind it, it runs
            # on the database thread while the transcript draws.
            try:
                total = self.history.count_messages(remote_uri=remote_uris, local_uri=local_uris, media_type=CONVERSATION_MEDIA_TYPES)
            except Exception as e:
                self.log_info('Cannot count stored messages: %s' % e)
                total = -1
            self._noteTotalHistoryMessages(total)

            # Whether anything OLDER than the page is worth fetching, which
            # is not the same question as how many rows the conversation
            # holds: that count includes the reply links, waveforms and read
            # receipts that never become bubbles, so comparing it against
            # what is on screen says "there is more" for a conversation that
            # is showing all of itself.
            #
            # renderable_cutoff with count=1 answers it exactly and for the
            # price of one indexed lookup: the newest row older than what we
            # have that WOULD draw, or None if there is no such row.
            try:
                older = self.history.renderable_cutoff(
                    remote_uri=remote_uris, local_uri=local_uris,
                    media_type=CONVERSATION_MEDIA_TYPES, count=1,
                    before_date=self.oldest_timestamp or self.history_before_date,
                    search_text=self.chatViewController.search_text,
                    exclude_related_actions=LOCATION_TICK_ACTIONS, category=category)
            except Exception as e:
                self.log_debug('Cannot tell whether older messages exist: %s' % e)
                older = None
                unknown = True
            else:
                unknown = False
            self._noteOlderMessagesAvailable(older is not None or unknown)

            # Which chips the CONVERSATION holds, not which the page holds.
            # The bar used to be built from the bubbles on screen, and a
            # page is now one category deep -- read off the page it would
            # offer the user a bar with one chip on it and no way back.
            try:
                categories = self.history.present_categories(
                    remote_uri=remote_uris, local_uri=local_uris,
                    media_type=CONVERSATION_MEDIA_TYPES)
            except Exception as e:
                self.log_info('Cannot read the categories present: %s' % e)
            else:
                self._noteAvailableCategories(categories)

    # A search shows the days on which the conversation has text messages
    # containing the text, each day whole, so the hits are read in their
    # context (as Blink Qt): the newest SEARCH_HIT_LIMIT hits, on at most the
    # newest SEARCH_DAY_LIMIT such days, at most SEARCH_CONTEXT_LIMIT rows of
    # those days. Nothing pages while searching.
    SEARCH_HIT_LIMIT = 200
    SEARCH_DAY_LIMIT = 30
    SEARCH_CONTEXT_LIMIT = 3000

    @objc.python_method
    def _replay_search(self, remote_uris, local_uris, text):
        """replay_history while searching, in its green thread."""
        category = self.active_category()
        started = time.time()
        try:
            hits = self.history.get_messages(
                remote_uri=remote_uris, local_uri=local_uris, media_type=CONVERSATION_MEDIA_TYPES,
                search_text=text, category='text', count=self.SEARCH_HIT_LIMIT,
                exclude_related_actions=LOCATION_TICK_ACTIONS)
            hit_ids = set()
            day_counts = {}
            for row in hits:
                if not row.msgid or row.msgid in hit_ids or _is_armoured_body(row.body):
                    continue
                hit_ids.add(row.msgid)
                # stored as naive UTC; a day is a local date, as the dividers show it
                day = row.time.replace(tzinfo=datetime.timezone.utc).astimezone().date().isoformat()
                day_counts[day] = day_counts.get(day, 0) + 1
            days = sorted(day_counts, reverse=True)[:self.SEARCH_DAY_LIMIT]
            rows = []
            if days:
                rows = self.history.get_messages(
                    remote_uri=remote_uris, local_uri=local_uris, media_type=CONVERSATION_MEDIA_TYPES,
                    days=days, category=category, count=self.SEARCH_CONTEXT_LIMIT,
                    exclude_related_actions=LOCATION_TICK_ACTIONS)
            context_rows = len(rows)
            rows = self._withRelatedRows(rows, category)
            messages = [row for row in reversed(rows)]
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.log_error('Cannot search the conversation for %r: %s' % (text, e))
            self._noteReplayFailed(str(e))
            return
        truncated = (len(hits) >= self.SEARCH_HIT_LIMIT or len(day_counts) > len(days)
                     or context_rows >= self.SEARCH_CONTEXT_LIMIT)
        self.log_info('Search for %r: %d message(s) on %d day(s), %d row(s) of those days in %.2fs%s%s'
                      % (text, len(hit_ids), len(days), len(messages), time.time() - started,
                         '' if not category else ', filtered by %s' % category,
                         ' (the newest only)' if truncated else ''))

        decrypted_bodies = {}
        if any(_is_armoured_body(message.body) for message in messages):
            from eventlib.twistedutil import block_on
            from PGPDecryptor import decrypt_in_thread, note_view_decrypt
            note_view_decrypt()
            try:
                decrypted_bodies = block_on(decrypt_in_thread(self._decrypt_history_messages, messages)) or {}
            except Exception as e:
                self.log_error('Cannot decrypt the searched days: %s' % e)
            note_view_decrypt()
        self.render_history_messages(messages, decrypted_bodies)
        self._noteOlderMessagesAvailable(False)
        self._applySearchResults(text, hit_ids, dict((day, day_counts[day]) for day in days), truncated)

    @objc.python_method
    @run_in_gui_thread
    def _applySearchResults(self, text, hit_ids, day_counts, truncated):
        # after render_history_messages, which is queued on the GUI thread first
        if self.chatViewController.search_text != text:
            return      # searched for something else since
        apply = getattr(self.chatViewController, 'applySearchResults', None)
        if apply is not None:
            apply(text, hit_ids, day_counts, truncated)

    @objc.python_method
    @run_in_gui_thread
    def _noteReplayFailed(self, reason):
        self.stopLoadingSpinner('the history query failed: %s' % reason)
        try:
            self.chatViewController.setHistoryNote(
                NSLocalizedString("Messages could not be loaded", "Label"))
        except AttributeError:
            pass

    @objc.python_method
    @run_in_gui_thread
    def _noteAvailableCategories(self, categories):
        """Hand the chip set to the transcript, on the GUI thread.

        This is read on the history thread and used by a control, and the
        rebuild it asks for is scheduled with an NSTimer -- which attaches
        to the run loop of whatever thread schedules it. Asked for from the
        history thread the timer never fired, and the pending flag it sets
        was never cleared, so the filter bar was rebuilt exactly once per
        conversation and then never again: the bar the user lost.
        """
        self.available_categories = categories
        self.log_debug('Conversation holds %s' % (', '.join(sorted(categories)) or 'no categories'))
        try:
            self.chatViewController.setNeedsFilterRebuild()
        except AttributeError:
            pass                        # a renderer with no filter bar

    @objc.python_method
    def _withRelatedRows(self, results, category):
        """Add the sidecar rows the page's messages hang off.

        An unfiltered page reaches back to a timestamp and takes every row
        in that span, so a recording's waveform and a reply's link arrive
        with the messages they belong to. A category page asks for one type
        of bubble, and those rows are of no type at all -- so they have to
        be asked for by the ids of the page they serve, or a filtered Audio
        view draws recordings with no waveform and quotes with no text.
        """
        if not category or not results:
            return results
        try:
            return self._mergeRelatedRows(results, category)
        except Exception as e:
            # The page itself is not worth losing over its trimmings. This
            # failed once and the transcript stayed empty with the spinner
            # running, because the whole replay is wrapped in one except.
            self.log_error('Cannot add the rows related to this page: %s' % e)
            return results

    @objc.python_method
    def _mergeRelatedRows(self, results, category):
        extra = self.history.related_messages([row.msgid for row in results])
        if not extra:
            return results
        seen = set(row.msgid for row in results)
        # Nothing older than the page itself. The cursor the next scroll
        # back pages from is the oldest row RENDERED, so a waveform that
        # happened to be stored before the recording it belongs to would
        # move the window past pictures that had never been drawn.
        oldest = min(row.time for row in results)
        merged = list(results) + [row for row in extra
                                  if row.msgid not in seen and row.time >= oldest]
        # The page arrives newest first and the renderer reverses it.
        merged.sort(key=lambda row: row.time, reverse=True)
        self.log_debug('Page carries %d related row(s) for %d %s message(s)'
                       % (len(merged) - len(results), len(results), category))
        return merged

    @objc.python_method
    @run_in_gui_thread
    def _noteOlderMessagesAvailable(self, available):
        """Whether scrolling back would find anything."""
        try:
            self.chatViewController.setMoreHistoryAvailable(available)
        except AttributeError:
            pass                        # a renderer with no history chrome

    @objc.python_method
    @run_in_gui_thread
    def _noteTotalHistoryMessages(self, total):
        """The conversation's stored-message total has arrived.

        On the GUI thread because it moves the loaded-range label, and it is
        reached from the history thread once the page has been handed over.
        The docstring said so before the decorator did: the request it makes
        arms a timer on the run loop of whichever thread asks, so from the
        history thread it armed one that could never fire and left the
        label's pending flag set for good -- and the range label and the
        search box then stayed hidden for the rest of the conversation.
        """
        self.total_history_messages = total
        self.log_debug('Conversation holds %s stored messages'
                       % ('an unknown number of' if total < 0 else total))
        try:
            self.chatViewController.setNeedsHistoryChrome()
        except AttributeError:
            pass                        # no renderer yet; the label will be
                                        # built from this when there is one

    @objc.python_method
    @run_in_green_thread
    def loadTrailForBubble(self, bubble_id):
        """Read one share's trail from the database, off the GUI thread.

        Called when a map comes into view whose stored trail is missing --
        a share recorded before the trail was kept on the origin row. Everything
        newer already carries its own trail and never gets here.
        """
        try:
            rows = self.history.location_ticks(bubble_id)
        except Exception as e:
            self.log_error('Cannot load the trail of %s: %s' % (bubble_id, e))
            return
        points = []
        for row in rows:
            try:
                payload = self._location_payload(
                    row.body,
                    metadata=row_metadata(row.metadata, row.related_action, row.related_msg_id),
                    content_type=row.content_type)
            except Exception:
                continue
            if not payload or payload.get('is_signal') or not payload.get('coords'):
                continue
            points.append(payload['coords'])
        self.log_debug('Trail of %s: %d point(s) from %d stored tick(s)'
                       % (bubble_id, len(points), len(rows)))
        if points:
            self._applyTrail(bubble_id, points)

    @objc.python_method
    @run_in_gui_thread
    def _applyTrail(self, bubble_id, points):
        """Put a loaded trail onto its bubble, oldest point first."""
        track = self.location_tracks.setdefault(bubble_id, [])
        for coords in points:
            append_track_point(track, coords)
            try:
                self.chatViewController.updateLocationMessage(
                    bubble_id, coords['latitude'], coords['longitude'],
                    coords['accuracy'], coords.get('destination'),
                    timestamp=coords.get('timestamp'))
            except Exception as e:
                self.log_error('Cannot extend the trail of %s: %s' % (bubble_id, e))
                return

    @objc.python_method
    def _pgp_key_id(self, key):
        """The short id of a PGP key, for a log line. Never raises."""
        from MessageHost import pgp_key_id
        return pgp_key_id(key)

    @objc.python_method
    def _pgp_key_ids(self, pgp_message):
        """The key ids a PGP message was encrypted to, sorted.

        This is the half of the answer the old log line never had: whether a
        message we cannot open was addressed to a key we simply do not hold.
        The ids are carried in the message's session-key packets, in the
        clear -- reading them needs no key at all.
        """
        from MessageHost import pgp_message_key_ids
        return pgp_message_key_ids(pgp_message)

    @objc.python_method
    def _decrypt_history_messages(self, messages):
        """Decrypt PGP-encrypted history messages off the GUI thread.

        Returns a dict ``{msgid: (text, encryption_label)}`` for every encrypted
        message in ``messages``. ``encryption_label`` is ``'verified'`` when the
        message was successfully decrypted and ``None`` otherwise (in which case
        ``text`` holds a placeholder so the GUI does not try to decrypt again).
        """
        from MessageHost import private_key_for_message, load_private_keys

        decrypted_bodies = {}
        # Which key opens a row is a property of the ROW, not of the account
        # this conversation is on now: a conversation moves account on its own
        # (a message arriving on another one takes it there), and the history
        # written before the move is sealed to the key of the account it was
        # written on. The conversation's own key is still tried first -- it is
        # the right one for almost every row, and matching it costs nothing.
        default_key = self.private_key
        have_a_key = bool(default_key) or bool(load_private_keys())
        # Reported once per conversation load, not once per message: a page
        # of history that we hold no key for is one fact, not a hundred.
        reported_missing = False
        reported_mismatch = False
        opened = 0
        unopened_keys = {}

        for message in messages:
            body = message.body
            if not body:
                continue

            stripped = body.strip()
            if not (stripped.startswith('-----BEGIN PGP MESSAGE-----') and stripped.endswith('-----END PGP MESSAGE-----')):
                continue

            if getattr(message, 'decrypted', None) == '2':
                # failed before; tried again when the private key changes
                decrypted_bodies[message.msgid] = (
                    'Encrypted message: %s' % (getattr(message, 'decryption_error', None)
                                               or 'no private key on this device can open it'), None)
                continue

            if not have_a_key:
                if not reported_missing:
                    reported_missing = True
                    self.log_info('No PGP private key loaded for account %s: %s has stored '
                                  'encrypted messages that cannot be opened'
                                  % (self.account.id, self.remote_uri))
                decrypted_bodies[message.msgid] = (
                    'Encrypted message: no private key is loaded for %s' % self.account.id, None)
                continue

            # Both are read in the except below, and a body that will not
            # even parse must not turn a decryption failure into a NameError.
            private_key = default_key
            pgpMessage = None
            try:
                pgpMessage = pgpy.PGPMessage.from_blob(stripped)
                private_key = private_key_for_message(pgpMessage, default_key)
                if private_key is None:
                    raise pgpy.errors.PGPError('no private key on this device opens it')
                decrypted_message = private_key.decrypt(pgpMessage)
            except (pgpy.errors.PGPDecryptionError, pgpy.errors.PGPError) as e:
                # A key we HOLD that cannot open the message is a different
                # fault from having no key at all, and it used to be reported
                # as the same sentence -- which is why "I have no key for
                # myself" was the symptom of a conversation carrying an
                # account whose key was never the one it was encrypted to.
                # The key ids on both sides say so outright.
                if not reported_mismatch:
                    reported_mismatch = True
                    self.log_error('Cannot decrypt stored message %s from %s: %s. '
                                   'Encrypted to key(s) %s; tried private key %s; '
                                   'this device holds %s'
                                   % (message.msgid, self.remote_uri, e,
                                      ', '.join(self._pgp_key_ids(pgpMessage)) or 'unknown',
                                      self._pgp_key_id(private_key) or 'none',
                                      ', '.join(sorted(load_private_keys())) or 'none'))
                for keyid in (self._pgp_key_ids(pgpMessage) or ['unknown']):
                    # one entry per key the message was sealed to
                    unopened_keys[keyid] = unopened_keys.get(keyid, 0) + 1
                decrypted_bodies[message.msgid] = (
                    'Encrypted message: no private key on this device can open it', None)
                try:
                    self.history.store_undecryptable_message(message.msgid, str(e) or 'no private key on this device opens it',
                                                             self._pgp_key_ids(pgpMessage) if pgpMessage is not None else None)
                except Exception:
                    pass
                continue

            text = pgp_plaintext(decrypted_message)
            if text is None:
                self.log_info('Decrypted message %s carried no payload' % message.id)
                continue

            opened += 1
            decrypted_bodies[message.msgid] = (text, 'verified')

            try:
                self.history.update_decrypted_message(message.msgid, text)
            except Exception as e:
                self.log_error('Failed to persist decrypted message %s: %s' % (message.msgid, str(e)))

        if unopened_keys:
            # The whole page in one sentence: how many opened, and which keys
            # the rest were sealed to. A conversation that is half readable is
            # not a broken key, it is two keys -- and this says so.
            self.log_info('Encrypted history for %s: %d opened with the keys we hold (%s); %s'
                          % (self.remote_uri, opened,
                             ', '.join(sorted(load_private_keys())) or 'none',
                             ', '.join('%d sealed to %s' % (n, keyid)
                                       for keyid, n in sorted(unopened_keys.items(),
                                                              key=lambda kv: -kv[1]))))

        return decrypted_bodies

    @objc.python_method
    @run_in_gui_thread
    def render_history_messages(self, messages, decrypted_bodies=None):
        if decrypted_bodies is None:
            decrypted_bodies = {}
        before = False
        if self.oldest_timestamp is not None:
            messages.reverse()
            before = True

#        self.log_info('Oldest message timestamp %s' % self.oldest_timestamp)

        if len(messages):
            # The OLDEST row of the page, whichever end of the list it is at.
            # messages[0] was the oldest on the first load and the NEWEST on
            # every scroll back, because the list is reversed a few lines up
            # -- so each scroll moved the window back by a single message and
            # re-read the fifty above it, which the renderer then skipped as
            # "already in the conversation". Asking for the minimum directly
            # is order-independent and says what it means.
            oldest_timestamp = min(message.time for message in messages)
            if self.oldest_timestamp is None or oldest_timestamp < self.oldest_timestamp:
                self.oldest_timestamp = oldest_timestamp

        self.log_debug('Render history started')
        self.message_count_from_history = len(messages)
        if len(messages):
            # No note. The scroll-back hint is composed by the chrome now,
            # which is the only place that knows both how many messages are
            # on screen and how many the conversation holds -- asserted from
            # here it was unconditional, so a conversation showing all
            # nineteen of its nineteen messages still offered to fetch more.
            self.chatViewController.setHistoryNote('')
        else:
            # Nothing came back at all: THE only evidence that history has
            # run out. It used to be inferred from a page returning as many
            # rows as the one before it -- which was a fair guess while a
            # page was a fixed row count, and is simply wrong now that a
            # page reaches back to whatever timestamp holds N messages: two
            # consecutive pages landing on the same row count is a
            # coincidence, not the end of the conversation. A conversation
            # with 4180 stored messages declared itself finished after 82.
            self.chatViewController.setHandleScrolling_(False)
            self.chatViewController.setHistoryNote(
                NSLocalizedString("There are no previous messages", "Label"))

        if len(messages):
            self.log_info('Render %d messages' % len(messages))
            message = messages[0]
            delta = datetime.date.today() - message.date

            if not self.chatViewController.scrolling_zoom_factor:
                if delta.days <= 2:
                    self.chatViewController.scrolling_zoom_factor = 1
                elif delta.days <= 7:
                    self.chatViewController.scrolling_zoom_factor = 2
                elif delta.days <= 31:
                    self.chatViewController.scrolling_zoom_factor = 3
                elif delta.days <= 90:
                    self.chatViewController.scrolling_zoom_factor = 4
                elif delta.days <= 180:
                    self.chatViewController.scrolling_zoom_factor = 5
                elif delta.days <= 365:
                    self.chatViewController.scrolling_zoom_factor = 6
                elif delta.days <= 3650:
                    self.chatViewController.scrolling_zoom_factor = 7

        call_id = None
        seen_sms = {}
        last_media_type = 'sms'
        last_chat_timestamp = None

        cpim_re = re.compile(r'^(?:"?(?P<display_name>[^<]*[^"\s])"?)?\s*<(?P<uri>.+)>$')

        i = 0
        icon_for_self = NSApp.delegate().contactsWindowController.iconPathForSelf()
        icon_for_remote = None

        for message in messages:
            #print('Render msg %3d %s before = %s' % (i, message.time, before))
            i = i + 1
            # Parent of the identity/alloc/configure/insert buckets: whatever
            # it holds beyond their sum is this loop's own per-row work --
            # metadata parsing, timestamps, the cpim regex -- plus the
            # location and file-transfer render paths, which have no buckets
            # of their own.
            _row = load_trace_tick()
            try:
                self.log_debug('Loaded message %d/%d id=%s content_type=%s media_type=%s direction=%s status=%s encryption=%s'
                               % (i, len(messages), message.msgid, message.content_type,
                                  message.media_type, message.direction, message.status,
                                  message.encryption or '-'))
            except Exception as e:
                self.log_debug('Loaded message %d/%d (cannot describe: %s)' % (i, len(messages), e))
            try:
                if message.content_type in ('text/pgp-public-key', 'text/pgp-private-key', 'application/sylk-message-remove', 'application/sylk-conversation-read', 'application/sylk-conversation-remove'):
                    continue
            
                if message.body.strip().startswith('-----BEGIN PGP PUBLIC KEY BLOCK-----'):
                    continue

                if is_file_transfer_notice(message.content_type, message.body):
                    continue

                if is_otr_wire_text(message.body):
                    # Stored OTR traffic: ciphertext no session can open any
                    # more, or a handshake line. Neither is conversation.
                    continue

                # An allow-list, and the whole reason it is safe to store
                # journal entries this build does not understand: a row of
                # some type invented later must never reach showMessage
                # and be drawn to the user as raw JSON.
                if not is_renderable_content_type(
                        message.content_type,
                        (LOCATION_CONTENT_TYPE, LEGACY_LOCATION_CONTENT_TYPE),
                        message.media_type):
                    self.log_debug('Not rendering %s message %s: no renderer for it'
                                   % (message.content_type, message.msgid))
                    continue

                recording = peaks_metadata(message.body)
                if recording is not None:
                    # A recording's waveform, stored as its own row. Never
                    # a bubble: it belongs to the transfer it names.
                    self.note_audio_metadata(recording)
                    continue

                link = reply_metadata(message.body)
                if link is not None:
                    # The record that some other row is a reply. Never a
                    # bubble of its own. Applied whichever side of its
                    # reply it is replayed from: earlier, and the bubble
                    # is built with the quote; later, and the bubble that
                    # is already on screen gains one.
                    self.note_reply_link(link)
                    continue

                caption = label_metadata(message.body)
                if caption is not None:
                    # A caption for a picture or a movie. Replayed in page
                    # order, which is not the order they were set in once
                    # the user scrolls back, so the newer one is kept rather
                    # than the last one seen.
                    self.note_media_label(caption)
                    continue

                if message.msgid not in self.message_peers:
                    self.message_peers[message.msgid] = self._peer_uri(message.remote_uri)

                if (message.direction == 'incoming' and message.status != MSG_STATE_DISPLAYED and message.media_type == ''
                        and self._receiptAllowed(message.time)):
                    self.not_read_queue.put(message.msgid)

                if message.sip_callid and message.media_type == 'sms':
                    try:
                        seen = seen_sms[message.sip_callid]
                    except KeyError:
                        seen_sms[message.sip_callid] = True
                    else:
                        self.log_info('Skip duplicate message %s' % message.sip_callid)
                        continue

                # Already on screen. The live path and this one meet
                # whenever something is sent into a conversation that has
                # not replayed yet -- a file dropped on a contact opens the
                # conversation, files the transfer, and the replay that
                # follows reads that very row back out of the database and
                # draws it a second time. The two copies do not even look
                # alike: the live one knows the plaintext file it just
                # wrote, the stored one carries the encrypted name and size
                # the server was given.
                #
                # Checked against the view rather than against a set kept
                # here, because the view is what would be showing the
                # duplicate.
                # getattr, because the old WebView renderer has no such
                # question to answer and is still reachable.
                already_shown = getattr(self.chatViewController,
                                        'hasRenderedMessage', None)
                if already_shown is not None and already_shown(message.msgid):
                    self.log_debug('Skip %s: already in the conversation' % message.msgid)
                    # Recorded even though nothing is drawn: the guard set is
                    # what a later journal copy of this message is tested
                    # against, and a row skipped here is still a row on screen.
                    self.msg_id_list.add(message.msgid)
                    continue

                if message.direction == 'outgoing':
                    icon = icon_for_self
                else:
                    sender_uri = sipuri_components_from_string(message.cpim_from)[0]
                    if not icon_for_remote:
                        icon_for_remote = NSApp.delegate().contactsWindowController.iconPathForURI(sender_uri)
                    icon = icon_for_remote

                try:
                    timestamp=ISOTimestamp(message.cpim_timestamp)
                except (DateParserError, TypeError) as e:
                    self.log_error('Failed to parse timestamp %s for message id %s: %s' % (message.cpim_timestamp, message.id, str(e)))
                    timestamp = ISOTimestamp.now()
                
                # NB an else-branch, not an allow-list: text/plain lands on
                # is_html=True and so gets tag-stripped and entity-unescaped
                # by display_text. Correcting that changes how 12k stored
                # messages draw, so it is left for a deliberate change of its
                # own. The call branch below sets is_html=False explicitly --
                # a record carries a displayName straight off the network and
                # must never reach the HTML renderer.
                is_html = False if message.content_type == 'text' else True
                
                components = sipuri_components_from_string(message.cpim_from)
                sender = components[1] or components[0] or message.cpim_from
                content = None
                encryption = None
                
                if message.body.strip().startswith('-----BEGIN PGP MESSAGE-----') and message.body.strip().endswith('-----END PGP MESSAGE-----'):
                    # Decryption already happened off the GUI thread in
                    # replay_history -> _decrypt_history_messages.
                    decrypted = decrypted_bodies.get(message.msgid)
                    if decrypted is None:
                        content = 'Encrypted message for which we have no private key'
                    else:
                        content, decrypted_encryption = decrypted
                        if decrypted_encryption:
                            encryption = decrypted_encryption

                sender = message.cpim_from
                recipient = message.cpim_to

                match = cpim_re.match(sender)
                if match:
                    sender = match.group('display_name') or match.group('uri')

                match = cpim_re.match(recipient)
                if match:
                    recipient = match.group('display_name') or match.group('uri')

                # msgid, not id: id is the database row number, and this set
                # is tested against the message id the network uses -- the
                # same one this row is drawn under below. Keyed on the row
                # number, every message replayed from history was invisible
                # to the guard, so the journal's copy of a message the user
                # had already sent drew a second bubble minutes later.
                if message.msgid not in self.msg_id_list:
                    if message.direction == 'incoming':
                        sender = self.normalizeSender(sender)
                    self.msg_id_list.add(message.msgid)
                    status = MSG_STATE_DEFERRED if (message.status == MSG_STATE_FAILED_LOCAL and message.direction == 'outgoing') else message.status

                    if message.content_type == CALL_CONTENT_TYPE:
                        # A call is drawn from its record, never from the
                        # stored body -- so wording improvements and outcomes
                        # this build learns later reach old rows with no
                        # migration.
                        stored_cdr = call_record(message.body, message.metadata)
                        if call_summary(stored_cdr, this_device_id()) is None:
                            self.log_debug('Not rendering call %s: unreadable record'
                                           % message.msgid)
                            continue
                        self.chatViewController.showCallMessage(
                            message.sip_callid, message.msgid, message.direction,
                            sender, icon, stored_cdr, timestamp, state=status,
                            history_entry=True,
                            encryption=encryption or message.encryption, before=before)
                        call_id = message.sip_callid
                        last_media_type = 'sms'
                        continue

                    if message.content_type == LEGACY_LOCATION_CONTENT_TYPE and content:
                        # The same caption, stored armoured and only now
                        # opened: the check above could only read cleartext.
                        caption = label_metadata(content)
                        if caption is not None:
                            self.note_media_label(caption)
                            continue

                    if message.content_type in (LOCATION_CONTENT_TYPE, LEGACY_LOCATION_CONTENT_TYPE):
                        # Rows are persisted exactly as they arrived --
                        # ciphertext coordinates plus the cleartext
                        # envelope in the metadata column -- so the
                        # coordinates are opened HERE, once, when a bubble
                        # is actually drawn. Older rows carry no metadata
                        # and hold the decrypted v1-shaped envelope in the
                        # body instead; passing None for their metadata is
                        # exactly what makes them decode as they always did.
                        payload = self._location_payload(
                            content or message.body,
                            metadata=row_metadata(message.metadata, message.related_action,
                                                  message.related_msg_id),
                            content_type=message.content_type)
                        if payload is None:
                            # A row we can no longer make sense of (a
                            # metadata flavour we don't render, or a
                            # ciphertext whose key is gone). Showing the
                            # raw JSON in the chat is worse than nothing.
                            continue

                        # On the initial load history is walked
                        # oldest-first, so notes, position updates and the
                        # "ended" stamp land in the order the events
                        # actually happened. Scrolling back in time walks
                        # it newest-first and prepends each entry, which
                        # `before` carries into the note renderer too.
                        self._post_location_note(payload, message.msgid, message.direction,
                                                 sender, timestamp, before=before)

                        if payload['is_signal']:
                            # A coordinate-free signal has no map: it is a
                            # breadcrumb plus, for a teardown, the footer
                            # stamped onto the session's bubble.
                            self._stamp_location_ended(payload, message.msgid)
                            call_id = message.sip_callid
                            last_media_type = 'sms'
                            continue

                        bubble_id = location_bubble_id(payload, message.msgid)
                        self._log_location_grouping(payload, message.msgid, bubble_id)
                        coords = payload['coords']
                        # A stored row carries the whole trail Blink
                        # accumulated while the share was running; a row
                        # written before trails existed carries none, and
                        # its single position becomes a one-point track.
                        stored_track = list(payload.get('track') or [])
                        if not stored_track:
                            append_track_point(stored_track, coords)
                        if bubble_id in self.location_bubble_ids:
                            # We already drew this share's bubble earlier
                            # in the loop, so one of the two rows holds
                            # the later position. Walking forwards that is
                            # this row (fold it in — last-update-wins);
                            # walking backwards it is the one already on
                            # screen, so leave that one alone.
                            if not before:
                                track = self.location_tracks.setdefault(bubble_id, [])
                                for point in stored_track:
                                    append_track_point(track, point)
                                self.chatViewController.updateLocationMessage(
                                    bubble_id, coords['latitude'], coords['longitude'],
                                    coords['accuracy'], coords['destination'],
                                    timestamp=coords.get('timestamp'),
                                )
                        else:
                            self.location_tracks[bubble_id] = stored_track
                            self.location_bubble_ids.add(bubble_id)
                            self.chatViewController.showLocationMessage(
                                message.sip_callid, bubble_id, message.direction,
                                sender, icon,
                                coords['latitude'], coords['longitude'], coords['accuracy'],
                                coords['maps_url'], timestamp, state=status,
                                history_entry=True,
                                encryption=encryption or message.encryption,
                                before=before,
                                destination=coords['destination'],
                                status_text=self.location_ended.get(bubble_id),
                                track=list(stored_track),
                                point_timestamp=coords.get('timestamp'),
                            )
                        call_id = message.sip_callid
                        last_media_type = 'sms'
                        continue

                    self.chatViewController.showMessage(message.sip_callid, message.msgid, message.direction, sender, icon, content or message.body, timestamp, recipient=recipient, state=status, is_html=is_html, history_entry=True, media_type = message.media_type, encryption=encryption or message.encryption, before=before)

                    # A message that never left, picked up again when the
                    # conversation is opened. Never one this conversation is
                    # already carrying: history is replayed more than once in
                    # the life of a window -- scrolling back, jumping to a
                    # date -- and each replay reads the same undelivered rows.
                    # Requeueing one that is already in flight also replaced
                    # the MessageInfo holding its pjsip_id, after which the
                    # heartbeat saw a message with no send behind it and put
                    # a third copy on the queue.
                    if (message.direction == 'outgoing'
                            and message.status == MSG_STATE_FAILED_LOCAL
                            and message.content_type == FILE_TRANSFER_CONTENT_TYPE
                            and message.msgid not in self.pending_transfers
                            and ISOTimestamp.now() - timestamp < datetime.timedelta(days=7)):
                        # A file that never went out. It must NOT go on the
                        # sending queue below: that queue sends SIP messages,
                        # and a transfer envelope handed to it is delivered
                        # as a text message full of JSON. The file waits in
                        # its own list instead, and goes when a route does.
                        self._restorePendingTransfer(message.msgid, message.body)

                    elif (message.direction == 'outgoing'
                            and message.status == MSG_STATE_FAILED_LOCAL
                            and message.content_type != FILE_TRANSFER_CONTENT_TYPE
                            and message.msgid not in self.messages
                            and self.bonjourNeighbourIsOnline()
                            and ISOTimestamp.now() - timestamp < datetime.timedelta(days=7)):

                        recipient = ChatIdentity(self._peer_uri(message.remote_uri), self.display_name)
                        if recipient.uri is self.target_uri:
                            encryption = 'verified' if self.pgp_encrypted else ''
                        else:
                            encryption = message.encryption or ''
                        mInfo = MessageInfo(message.msgid, sender=self.account, recipient=recipient, timestamp=timestamp, content=message.body, status=message.status, encryption=encryption)
                        
                        self.log_info('Resending message %s to %s' % (message.msgid, recipient))
                        mInfo.queued = True
                        self.messages[mInfo.id] = mInfo
                        self.outgoing_queue.put(mInfo)
                        if not self.routes:
                            self.lookup_destination(self.target_uri)

                #self.log_info('Render %d %s history message %s status=%s' % (id, message.direction, message.msgid, message.status))

                call_id = message.sip_callid
                last_media_type = 'chat' if message.media_type == 'chat' else 'sms'
                if message.media_type == 'chat':
                    last_chat_timestamp = timestamp
            except Exception as e:
                print('Render message exception: %s' % str(e))
            finally:
                # In a finally so that rows the loop SKIPS are counted too:
                # every sidecar and every live-location tick leaves the body
                # through a continue, and with the bucket after the try their
                # cost was invisible -- the call count never matched the rows
                # fetched. What this bucket costs beyond the drawn messages is
                # what the skipped rows are worth removing.
                load_trace_bucket('row (parent)', _row)

        try:
            loaded = len(self.chatViewController.rendered_messages)
        except TypeError:
            loaded = 0
        # Two different counts, and reporting only the first one read as ten
        # missing messages: rendered_messages holds everything the renderer
        # put in the transcript, INCLUDING the system notes a location share
        # or an encryption change leaves behind, while the range label counts
        # messages -- notes and day dividers are neither dated nor sent by
        # anyone, so they are not part of "40 messages, 14 Aug - 29 Aug".
        try:
            _, _, in_view = self.chatViewController.loadedMessageRange()
        except Exception:
            in_view = loaded
        notes = max(loaded - in_view, 0)
        self.log_info('Render history completed: %d message(s) in view%s; '
                      'page rows=%d, stored=%s, filter=%s, categories=%s'
                      % (in_view, '' if not notes else ', %d system note(s)' % notes,
                         self.message_count_from_history, self.total_history_messages,
                         self.active_category() or 'all',
                         ','.join(str(c) for c in self.available_categories)
                         if self.available_categories else 'none'))
        self.stopLoadingSpinner('the history page came back with %d row(s), %d in view'
                                % (self.message_count_from_history, in_view))

        # Bubbles exist but have not been measured yet: the transcript is only
        # on screen after the coalesced layout pass, so that is what ends the
        # trace. With nothing to lay out, this is the end.
        # The range is read off the bubbles, so it can only be right once
        # they are all in. Asked for here as well as per insert: a replay
        # that draws nothing new (a second pass, a journal sync) still has
        # to put the range back over whatever the scroll handler wrote.
        self.chatViewController.setNeedsHistoryChrome()

        load_trace_note(self.trace_key, '%d drawn' % in_view)
        if notes:
            load_trace_note(self.trace_key, '%d notes' % notes)
        load_trace_mark(self.trace_key, 'render')
        if loaded:
            load_trace_arm(self.trace_key)
            try:
                self.chatViewController.messageListView._load_trace_key = self.trace_key
            except AttributeError:
                load_trace_finish(self.trace_key)
        else:
            load_trace_label(self.trace_key, 'empty')
            load_trace_finish(self.trace_key)

        if not self.incoming_queue_started:
            self.incoming_queue.start()
            #self.log_info('Render queue started')
            self.incoming_queue_started = True
 
    @objc.python_method
    def peer_display_name(self):
        """The name to put on the other party's bubbles and banners.

        display_name is whatever this viewer was opened with: for a
        Bonjour neighbour that is the name their machine announces --
        "Name (computer)" -- or, for a conversation restored from history
        with nobody on the network, nothing at all. The nickname the user
        gave them wins over both, exactly as it does in the contact list
        and the conversation header.
        """
        name = str(self.display_name or '')
        if self.account is BonjourAccount():
            try:
                from ContactListModel import bonjour_display_name
                return bonjour_display_name(self.instance_id, name) or name
            except Exception as e:
                self.log_debug('Cannot read the name of neighbour %s: %s'
                               % (self.instance_id, e))
        return name

    @objc.python_method
    def normalizeSender(self, sender):
        """The name to draw on an incoming bubble, given what history kept.

        cpim_from holds whatever key the conversation is filed under, and
        for a Bonjour neighbour that key is their instance id -- so every
        bubble they ever sent was headed by a UUID. The loopback
        placeholder a conversation restored from history is addressed by
        reads no better. Any key that means "the other party in this
        conversation" becomes their name.
        """
        name = self.peer_display_name()
        if not name:
            return sender
        text = str(sender or '')
        if not text:
            return name
        if self.account is BonjourAccount():
            # A Bonjour conversation has exactly two ends, so an incoming
            # message is from the neighbour whatever key or announced name
            # the row carries -- and the announced one is "Name (computer)",
            # which is the computer said twice with the header below.
            return name
        keys = {self.remote_uri, self.conversation_peer_uri()}
        if self.instance_id:
            keys.add(str(self.instance_id))
            keys.add('urn:uuid:%s' % self.instance_id)
        return name if (text in keys or is_placeholder_uri(text)) else text

    @objc.python_method
    def requestPublicKeyIfMissing(self):
        """Ask the server for the peer's key, at most once per launch.

        Called when a conversation is opened and again when the user sends
        something. Nothing happens if the key is already on disc, if PGP is
        off for the account, or if this address has been asked once already
        -- including by an earlier viewer for the same address, which is
        what closing and reopening a conversation produces.
        """
        if self.public_key is not None:
            return
        if not pgp_enabled_for_account(self.account):
            return
        key = (str(getattr(self.account, 'id', '')), str(self.remote_uri))
        if self.public_key_requested or key in _public_key_lookups:
            return
        self.public_key_requested = True
        _public_key_lookups.add(key)
        self.requestPublicKey()

    @objc.python_method
    def requestPublicKey(self):
        self.log_info('Request public key...')
        if '@' in self.remote_uri and 'bonjour' not in self.local_uri:
            self.sendMessage('Public key lookup', 'application/sylk-api-pgp-key-lookup')

    @property
    def chatWindowController(self):
        return NSApp.delegate().chatWindowController

    @objc.python_method
    def startEncryption(self):
        if not self.otr_enabled:
            # The only way here with OTR off is a menu built before the
            # setting changed. Refusing is the honest answer: negotiation
            # would start an OTR session the account has said it does not
            # want, and the menu the click came from no longer exists.
            self.log_info('Not starting OTR: it is disabled for account %s' % self.account.id)
            return
        self.encryption.start()
        self.otr_negotiation_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(30, self, "otrNegotiationTimeout:", None, False)
 
    def otrNegotiationTimeout_(self, timer):
        if not self.encryption.active:
            self.chatViewController.showSystemMessage("Recipient did not answer to OTR encryption request", ISOTimestamp.now(), is_error=True)

        if self.otr_negotiation_timer:
            self.otr_negotiation_timer.invalidate()
        self.otr_negotiation_timer = None

    @objc.IBAction
    def userClickedEncryptionMenu_(self, sender):
        tag = sender.tag()
        if tag == 1: # active
            if self.encryption.active:
                self.stopEncryption()
            else:
                self.startEncryption()
                
        elif tag == 5: # verified
            self.encryption.verified = not self.encryption.verified

        elif tag == 6: # SMP window
            self.showOTRVerification()

        elif tag == 7:
            NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_("https://otr.cypherpunks.ca/Protocol-v3-4.0.0.html"))

        elif tag == 11: # ask the server for the peer's public key
            self.log_info('Looking up the public key of %s' % self.remote_uri)
            self.sendMessage('Public key lookup', 'application/sylk-api-pgp-key-lookup')

        elif tag == 12: # push my public key to the peer
            self.sendMyPublicKey(force=True)

        elif tag == 10:
            NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_("https://www.openpgp.org/about/standard/"))


OTRTransport.register(SMSViewController)
