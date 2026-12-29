# Copyright (C) 2009-2026 AG Projects. See LICENSE for details.
#

from AppKit import (NSAlertDefaultReturn,
                    NSApp,
                    NSEventTrackingRunLoopMode,
                    NSRunAlertPanel)

from Foundation import (NSBundle,
                        NSLocalizedString,
                        NSObject,
                        NSProcessInfo,
                        NSRunLoop,
                        NSRunLoopCommonModes,
                        NSThread,
                        NSTimer,
                        NSURL,
                        NSWorkspace)
import objc
import json

import os
import re
import sys
import time
import urllib.request, urllib.parse, urllib.error
import uuid
import zipfile
import zlib
import traceback
import platform

from itertools import chain
from datetime import datetime

from application.notification import IObserver, NotificationCenter, NotificationData
from application.python import Null
from application.python.types import Singleton
from application.system import host

from zope.interface import implementer

from resources import ApplicationData
from resources import Resources
from sipsimple.account import Account, AccountManager, BonjourAccount
from sipsimple.application import SIPApplication
from sipsimple.audio import WavePlayer
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import SIPURI, ToHeader, SIPCoreError, Route, Header


# Sylk-flavoured ZRTP-over-in-dialog-MESSAGE is now handled entirely by
# the SDK: when the local account's RTP encryption is configured for
# opportunistic or zrtp, sipsimple.session.Session adds the X-Sylk-ZRTP
# capability header automatically on INVITE/200 OK and runs the
# X25519+HKDF handshake when SDES was negotiated and the peer signaled
# the same capability. Apps only observe the new
# SIPSessionSylkZRTPStateChanged notification — see SessionController's
# _NH_SIPSessionSylkZRTPStateChanged handler.
from sipsimple.lookup import DNSLookup
from sipsimple.session import Session, SessionManager, IllegalStateError, IllegalDirectionError
from sipsimple.streams.rtp.audio import AudioStream
from sipsimple.streams.rtp.video import VideoStream
from sipsimple.threading.green import run_in_green_thread
from sipsimple.util import ISOTimestamp

from AlertPanel import AlertPanel
from AudioController import AudioController
from AccountSettings import AccountSettings
from BlinkLogger import BlinkLogger
from ContactListModel import BlinkPresenceContact, BonjourBlinkContact
from ChatController import ChatController, BlinkChatStream
from FileTransferController import FileTransferController
from FileTransferSession import OutgoingPushFileTransferHandler
from HistoryManager import ChatHistory, SessionHistory
from HistoryManager import SessionHistoryReplicator, AccountDataRemover
from HistoryManager import preview_call
from MessageHost import CALL_CONTENT_TYPE, build_call_record, call_summary, dominant_media
from MessageHost import this_device_id
from HistoryManager import is_blocked_party
from StereoCalls import StereoCalls
from MediaStream import STATE_IDLE, STATE_CONNECTED, STATE_CONNECTING, STATE_DNS_LOOKUP, STATE_DNS_FAILED, STATE_FINISHED, STATE_FAILED
from MediaStream import STREAM_IDLE, STREAM_FAILED, STREAM_CONNECTED, STREAM_CANCELLING
from SessionRinger import Ringer
from SessionInfoController import SessionInfoController
from SIPManager import SIPManager
from VideoController import VideoController
from interfaces.itunes import MusicApplications
from util import format_identity_to_string, normalize_sip_uri_for_outgoing_session, sip_prefix_pattern, sipuri_components_from_string, run_in_gui_thread, checkValidPhoneNumber, local_to_utc, osx_version, canonical_pstn_uri, is_conference_uri


SessionIdentifierSerial = 0
OUTBOUND_AUDIO_CALLS = 0

StreamHandlerForType = {
    "chat" : ChatController,
    "audio" : AudioController,
    "file-transfer" : FileTransferController,
    "video": VideoController
}


def _sdp_text(value):
    return value.decode() if isinstance(value, bytes) else str(value or '')


def offered_video_sdp_lines(sdp):
    """'Proposed video SDP: H264/90000 (PT 100, profile-level-id=42e01e;packetization-mode=1), ...' for every
    m=video of an SDP we send (sipsimple FrozenSDPSession): what the INVITE / re-INVITE really carries."""
    lines = []
    for media in getattr(sdp, 'media', None) or []:
        if _sdp_text(media.media) != 'video' or not media.port:
            continue
        rtpmap, fmtp, direction = {}, {}, 'sendrecv'
        for attribute in media.attributes:
            name, value = _sdp_text(attribute.name), _sdp_text(attribute.value)
            if name in ('rtpmap', 'fmtp'):
                pt, _, rest = value.partition(' ')
                (rtpmap if name == 'rtpmap' else fmtp)[pt] = rest.strip()
            elif name in ('sendrecv', 'sendonly', 'recvonly', 'inactive'):
                direction = name
        codecs = []
        for pt in (_sdp_text(format) for format in media.formats):
            name = rtpmap.get(pt, 'PT %s' % pt)
            if name.partition('/')[0].upper() in ('RTX', 'RED', 'ULPFEC', 'FLEXFEC-03'):
                continue
            codecs.append('%s (PT %s, %s)' % (name, pt, fmtp[pt]) if pt in fmtp else '%s (PT %s)' % (name, pt))
        lines.append('Proposed video SDP: %s, %s' % (', '.join(codecs) or 'no codecs', direction))
    return lines


EVENT_NAMES = {1: 'mouse down', 2: 'mouse up', 3: 'right mouse down', 4: 'right mouse up', 5: 'mouse moved',
               10: 'key down', 11: 'key up', 13: 'AppKit', 14: 'system', 15: 'application', 16: 'periodic'}


def call_origin():
    """What is starting a call, for the log: the functions that led here, innermost first, and the last event the
    application got with its age (a call nobody at the computer asked for has an old one, or none)."""
    try:
        names = []
        frame = sys._getframe(1)
        while frame is not None and len(names) < 10:
            code = frame.f_code
            if code.co_name not in ('wrapper', 'startCompositeSessionWithStreamsOfTypes', 'startSessionWithStreamOfType'):
                names.append('%s:%s' % (os.path.splitext(os.path.basename(code.co_filename))[0], code.co_name))
            frame = frame.f_back
        event = NSApp.currentEvent() if NSThread.isMainThread() else None
        if event is None:
            last_event = 'none'
        else:
            age = NSProcessInfo.processInfo().systemUptime() - event.timestamp()
            last_event = '%s %.1fs ago' % (EVENT_NAMES.get(int(event.type()), 'type %d' % event.type()), age)
        return '%s; last event: %s' % (' < '.join(names) or '?', last_event)
    except Exception as e:      # only a log line: never in the way of the call
        return 'unknown (%s)' % e


def local_camera_problem():
    """Why the camera cannot be sent in a call, or None when it can. When no camera opens
    the SDK falls back to its Null device (no real name), and a camera that failed to
    reopen (another resolution, a device that went away) stays closed: attaching it to
    the call's video transport then fails the whole call."""
    device = getattr(SIPApplication, 'video_device', None)
    if device is None or getattr(device, 'producer', None) is None:
        return 'no video device'
    if device.real_name in (None, 'Null video device'):
        return 'no camera could be opened'
    if not getattr(device, 'muted', False):
        try:
            device.producer.start()     # a no-op on a running camera, a closed one raises
        except SIPCoreError as e:
            return str(e) or 'the camera cannot be started'
    return None


def zip_folder_for_transfer(folder):
    """Compress a dropped folder into .tmp_file_transfers. Path, or None.

    A folder can be dragged onto a contact as easily as a file, and it has
    to become one file before it can be sent by any route. Lifted out of
    the MSRP path so the upload path compresses it identically -- two
    implementations of "what does a dropped folder become" would sooner or
    later disagree.
    """
    base_name = os.path.basename(folder)
    dir_name = os.path.dirname(folder)
    zip_folder = ApplicationData.get('.tmp_file_transfers')
    if not os.path.exists(zip_folder):
        os.mkdir(zip_folder, 0o700)

    zip_file = '%s/%s.zip' % (zip_folder, base_name)
    if os.path.isfile(zip_file):
        i = 1
        while True:
            zip_file = '%s/%s_%d.zip' % (zip_folder, base_name, i)
            if not os.path.isfile(zip_file):
                break
            i += 1

    zf = zipfile.ZipFile(zip_file, mode='w')
    try:
        BlinkLogger().log_info("Compressing folder %s to %s" % (folder, zip_file))
        for root, dirs, files in os.walk(folder):
            for name in files:
                _file = os.path.join(root, name)
                arcname = _file[len(dir_name) + 1:]
                zf.write(_file, compress_type=zipfile.ZIP_DEFLATED, arcname=arcname)
    except Exception as exc:
        BlinkLogger().log_error("Error compressing %s to %s: %s" % (folder, zip_file, exc))
        return None
    finally:
        zf.close()
    return zip_file


@implementer(IObserver)
class SessionControllersManager(object, metaclass=Singleton):

    def __init__(self):
        BlinkLogger().log_debug('Starting Sessions Manager')
        self.notification_center = NotificationCenter()
        self.notification_center.add_observer(self, name='AudioStreamGotDTMF')
        self.notification_center.add_observer(self, name='BlinkSessionDidEnd')
        self.notification_center.add_observer(self, name='BlinkSessionDidFail')
        self.notification_center.add_observer(self, name='BlinkShouldTerminate')
        self.notification_center.add_observer(self, name='SIPApplicationDidStart')
        self.notification_center.add_observer(self, name='SIPApplicationWillEnd')
        self.notification_center.add_observer(self, name='SIPSessionNewIncoming')
        self.notification_center.add_observer(self, name='SIPSessionNewOutgoing')
        self.notification_center.add_observer(self, name='SIPSessionDidStart')
        self.notification_center.add_observer(self, name='SIPSessionDidFail')
        self.notification_center.add_observer(self, name='SIPSessionDidEnd')
        self.notification_center.add_observer(self, name='SIPSessionNewProposal')
        self.notification_center.add_observer(self, name='SIPSessionProposalRejected')
        self.notification_center.add_observer(self, name='SystemWillSleep')
        self.notification_center.add_observer(self, name='SystemDidWakeUpFromSleep')
        self.notification_center.add_observer(self, name='MediaStreamDidInitialize')
        self.notification_center.add_observer(self, name='MediaStreamDidEnd')
        self.notification_center.add_observer(self, name='MediaStreamDidFail')

        self.sessionControllers = []
        self.ringer = None
        self.incomingSessions = set()
        self.activeAudioStreams = set()
        self.redial_uri = None

        SessionHistoryReplicator()
        AccountDataRemover()

        # Remote pointer on shared screens (capabilities, share start/stop and
        # pointer messages inside calls). Not every target ships it.
        try:
            from ScreenPointerController import ScreenPointerManager
        except ImportError:
            pass
        else:
            ScreenPointerManager()

    @property
    def pause_music(self):
        return SIPSimpleSettings().audio.pause_music and NSApp.delegate().pause_music_enabled

    @property
    def alertPanel(self):
        return NSApp.delegate().contactsWindowController.alertPanel

    @property
    def audioSessions(self):
        return (sess.session for sess in self.sessionControllers if sess.hasStreamOfType("audio"))

    @property
    def videoSessions(self):
        return (sess.session for sess in self.sessionControllers if sess.hasStreamOfType("video"))

    @property
    def connectedVideoSessions(self):
        return list(sess.session for sess in self.sessionControllers if sess.hasStreamOfType("video") and sess.state == STATE_CONNECTED)

    @property
    def dndSessions(self):
        return any(sess.session for sess in self.sessionControllers if sess.do_not_disturb_until_end)

    @property
    def chatSessions(self):
        return (sess.session for sess in self.sessionControllers if sess.hasStreamOfType("chat"))

    def addControllerWithSession_(self, session):
        sessionController = SessionController.alloc().initWithSession_(session)
        self.sessionControllers.append(sessionController)
        return sessionController

    def addControllerWithAccount_target_displayName_contact_(self, account, target_uri, display_name, contact):
        sessionController = SessionController.alloc().initWithAccount_target_displayName_contact_(account, target_uri, display_name, contact)
        self.sessionControllers.append(sessionController)
        return sessionController

    def addControllerWithSessionTransfer_(self, session):
        sessionController = SessionController.alloc().initWithSessionTransfer_(session)
        self.sessionControllers.append(sessionController)
        return sessionController

    def removeController(self, controller):
        try:
            self.sessionControllers.remove(controller)
        except ValueError:
            pass

        NSApp.delegate().contactsWindowController.toggleOnThePhonePresenceActivity()

    def sessionControllerForSession(self, session):
        try:
            controller = next((controller for controller in self.sessionControllers if controller.session == session))
        except StopIteration:
            return None
        else:
            return controller

    def startIncomingSession(self, session, streams, answeringMachine=False, add_to_conference=False):
        session_controller = self.sessionControllerForSession(session)
        if session.state in ('terminating', 'terminated'):
            if session_controller is not None:
                session_controller.log_info('Session was already terminated')
            else:
                BlinkLogger().log_info('Session was already terminated')
            return

        if session_controller is None:
            session_controller = self.addControllerWithSession_(session)
        session_controller.setAnsweringMachineMode_(answeringMachine)
        session_controller.handleIncomingStreams(streams, is_update=False, add_to_conference=add_to_conference)

    def closeAllSessions(self):
        if self.sessionControllers:
            BlinkLogger().log_info('Ending all sessions')

            for session in self.sessionControllers[:]:
                session.end()

    def isProposedMediaTypeSupported(self, streams, session=None):
        settings = SIPSimpleSettings()

        stream_type_list = list(set(stream.type for stream in streams))

        if 'screen-sharing' in stream_type_list:
            # VNC over MSRP is gone: screens are shared as a video input now
            BlinkLogger().log_info("Screen sharing over MSRP is not supported")
            return False

        if settings.file_transfer.disabled and 'file-transfer' in stream_type_list:
            BlinkLogger().log_info("File Transfers are disabled")
            return False

        if 'chat' in stream_type_list and not settings.chat.enable_msrp_chat:
            # One-to-one MSRP chat is switched off, so an ordinary peer's chat
            # offer is refused. A conference server marks itself isfocus and
            # its chat is part of the room, not a one-to-one conversation, so
            # it goes through untouched.
            if session is None or not session.remote_focus:
                BlinkLogger().log_info("MSRP chat is not enabled")
                return False

        if 'video' in stream_type_list:
            return self.isMediaTypeSupported('video')

        return True

    def isMediaTypeSupported(self, type):
        settings = SIPSimpleSettings()

        if settings.file_transfer.disabled and type == 'file-transfer':
            #BlinkLogger().log_info("File Transfers are disabled")
            return False

        if type == 'chat':
            # One-to-one MSRP chat. A conference room's chat is not governed
            # by it: SessionController.allowsStreamOfType() exempts conferences
            # before asking here, and Join Conference is not gated on it.
            return settings.chat.enable_msrp_chat

        # Short messages are always available: they are how a conversation is
        # written now, not an opt-in feature.

        if type == 'video':
            return True
        
        return True

    def isPeerToPeerChatEnabled(self):
        """Whether an MSRP chat session may be offered to a single peer.

        chat.enable_msrp_chat governs one-to-one chat only: the chat window,
        the Invite to Chat entries and the IM button. A conference room runs
        its chat over the same MSRP plane but is not covered by the
        preference -- Join Conference keeps working with it switched off.
        """
        return self.isMediaTypeSupported('chat')

    def log_incoming_session_missed(self, controller, data):
        # Calls group step 1: proof the hook fired at all, before any
        # media-type guard. The detailed preview follows further down,
        # but only for audio sessions.
        BlinkLogger().log_debug('[cdr] hook %s %s streams=%s' %
                               ('incoming', 'missed', ','.join(getattr(data, 'streams', ()) or ('-',))))
        account = controller.account
        media_type = ",".join(data.streams)
        participants = ",".join(data.participants)
        local_uri = 'bonjour@local' if account is BonjourAccount() else format_identity_to_string(account)
        remote_uri = format_identity_to_string(controller.target_uri).lower() if account is not BonjourAccount() else controller.device_id
        focus = "1" if data.focus else "0"
        failure_reason = ''
        duration = 0
        call_id = data.call_id if data.call_id is not None else str(uuid.uuid1())
        from_tag = data.from_tag if data.from_tag is not None else ''
        to_tag = data.to_tag if data.to_tag is not None else ''

        self.add_to_session_history(controller.history_id, media_type, 'incoming', 'missed', failure_reason, local_to_utc(data.timestamp), local_to_utc(data.timestamp), duration, local_uri, remote_uri, focus, participants, call_id, from_tag, to_tag, controller.answering_machine_filename, json.dumps(controller.encryption), controller.display_name or '', controller.device_id or '', str(controller.target_uri))

        if 'audio' in data.streams:
            message = 'Missed call'
            record = build_call_record(call_id, 'incoming', 'missed', duration=0,
                                       remote_party=remote_uri,
                                       display_name=controller.display_name or '',
                                       start_time=local_to_utc(data.timestamp),
                                       stop_time=local_to_utc(data.timestamp),
                                       media=data.streams, from_tag=from_tag, to_tag=to_tag,
                                       local=self.call_local_block(controller, data.streams))
            # The media that was negotiated. Whether it was missed is the
            # record's outcome and the notification's missed flag, not this.
            media_type = dominant_media(data.streams)
            direction = 'incoming'
            status = 'delivered'
            cpim_from = data.target_uri
            cpim_to = local_uri
            timestamp = str(ISOTimestamp.now())

            # Read-only Calls group preview -- logs only, writes nothing.
            # See docs/PSTN-CALLS-GROUP.md; preview_call lives in HistoryManager.
            preview_call('live', 'incoming', 'missed', account=account,
                         local_uri=local_uri, remote_uri=remote_uri,
                         call_id=call_id, history_id=controller.history_id,
                         media_type=media_type, summary="Missed Incoming Call")
            self.add_to_chat_history(controller.history_id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id=call_id, record=record)
            NotificationCenter().post_notification('AudioCallLoggedToHistory', sender=self, data=NotificationData(direction='incoming', missed=True, history_entry=False, remote_party=format_identity_to_string(controller.target_uri), local_party=local_uri if account is not BonjourAccount() else 'bonjour@local', check_contact=True))
        NotificationCenter().post_notification('SIPSessionLoggedToHistory', sender=self)

    def log_incoming_session_voicemail(self, controller, data):
        # Calls group step 1: proof the hook fired at all, before any
        # media-type guard. The detailed preview follows further down,
        # but only for audio sessions.
        BlinkLogger().log_debug('[cdr] hook %s %s streams=%s' %
                               ('incoming', 'voicemail', ','.join(getattr(data, 'streams', ()) or ('-',))))
        account = controller.account
        media_type = ",".join(data.streams)
        participants = ",".join(data.participants)
        local_uri = 'bonjour@local' if account is BonjourAccount() else format_identity_to_string(account)
        remote_uri = format_identity_to_string(controller.target_uri).lower() if account is not BonjourAccount() else controller.device_id
        focus = "1" if data.focus else "0"
        failure_reason = ''
        duration = 0
        call_id = data.call_id if data.call_id is not None else str(uuid.uuid1())
        from_tag = data.from_tag if data.from_tag is not None else ''
        to_tag = data.to_tag if data.to_tag is not None else ''

        self.add_to_session_history(controller.history_id, media_type, 'incoming', 'missed', failure_reason, local_to_utc(data.timestamp), local_to_utc(data.timestamp), duration, local_uri, remote_uri, focus, participants, call_id, from_tag, to_tag, controller.answering_machine_filename, json.dumps(controller.encryption), controller.display_name or '', controller.device_id or '', str(controller.target_uri))

        if 'audio' in data.streams:
            message = 'Voicemail'
            record = build_call_record(call_id, 'incoming', 'voicemail', duration=0,
                                       remote_party=remote_uri,
                                       display_name=controller.display_name or '',
                                       start_time=local_to_utc(data.timestamp),
                                       stop_time=local_to_utc(data.timestamp),
                                       media=data.streams, from_tag=from_tag, to_tag=to_tag,
                                       local=self.call_local_block(controller, data.streams))
            # The media that was negotiated. Whether it was missed is the
            # record's outcome and the notification's missed flag, not this.
            media_type = dominant_media(data.streams)
            direction = 'incoming'
            status = 'delivered'
            cpim_from = data.target_uri
            cpim_to = local_uri
            timestamp = str(ISOTimestamp.now())

            # Read-only Calls group preview -- logs only, writes nothing.
            # See docs/PSTN-CALLS-GROUP.md; preview_call lives in HistoryManager.
            preview_call('live', 'incoming', 'voicemail', account=account,
                         local_uri=local_uri, remote_uri=remote_uri,
                         call_id=call_id, history_id=controller.history_id,
                         media_type=media_type, summary="Missed Incoming Call (voicemail)")
            self.add_to_chat_history(controller.history_id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id=call_id, record=record)
            NotificationCenter().post_notification('AudioCallLoggedToHistory', sender=self, data=NotificationData(direction='incoming', missed=True, history_entry=False, remote_party=format_identity_to_string(controller.target_uri), local_party=local_uri if account is not BonjourAccount() else 'bonjour@local', check_contact=True))
        NotificationCenter().post_notification('SIPSessionLoggedToHistory', sender=self)

    def log_incoming_session_ended(self, controller, data):
        # Calls group step 1: proof the hook fired at all, before any
        # media-type guard. The detailed preview follows further down,
        # but only for audio sessions.
        BlinkLogger().log_debug('[cdr] hook %s %s streams=%s' %
                               ('incoming', 'completed', ','.join(getattr(data, 'streams', ()) or ('-',))))
        account = controller.account
        session = controller.session
        media_type = ",".join(data.streams)
        participants = ",".join(data.participants)
        local_uri = 'bonjour@local' if account is BonjourAccount() else format_identity_to_string(account)
        remote_uri = format_identity_to_string(controller.target_uri).lower() if account is not BonjourAccount() else controller.device_id
        focus = "1" if data.focus else "0"
        failure_reason = ''
        if session.start_time is None and session.end_time is not None:
            # Session could have ended before it was completely started
            session.start_time = session.end_time

        try:
            duration = session.end_time - session.start_time
        except TypeError:
            seconds = 0
            session.end_time = ISOTimestamp.now()
            session.start_time = ISOTimestamp.now()
        else:
            seconds = duration.seconds

        call_id = data.call_id if data.call_id is not None else str(uuid.uuid1())
        from_tag = data.from_tag if data.from_tag is not None else ''
        to_tag = data.to_tag if data.to_tag is not None else ''

        self.add_to_session_history(controller.history_id, media_type, 'incoming', 'completed', failure_reason, local_to_utc(session.start_time), local_to_utc(session.end_time), seconds, local_uri, remote_uri, focus, participants, call_id, from_tag, to_tag, controller.answering_machine_filename, json.dumps(controller.encryption), controller.display_name or '', controller.device_id or '', str(controller.target_uri))

        if 'audio' in data.streams:
            duration = self.get_printed_duration(session.start_time, session.end_time)
        message = 'Incoming call'
        record = build_call_record(call_id, 'incoming', 'completed', duration=seconds,
                                   remote_party=remote_uri,
                                   display_name=controller.display_name or '',
                                   start_time=local_to_utc(session.start_time),
                                   stop_time=local_to_utc(session.end_time),
                                   media=data.streams, from_tag=from_tag, to_tag=to_tag,
                                   # This device took the call. Every other
                                   # device of this account rang and did not,
                                   # and reads the same record as answered
                                   # elsewhere because of this field.
                                   answered_by=this_device_id(),
                                   local=self.call_local_block(controller, data.streams))
        media_type = dominant_media(data.streams)
        direction = 'incoming'
        status = 'delivered'
        cpim_from = data.target_uri
        cpim_to = format_identity_to_string(account)
        timestamp = str(ISOTimestamp.now())

        # Read-only Calls group preview -- logs only, writes nothing.
        # See docs/PSTN-CALLS-GROUP.md; preview_call lives in HistoryManager.
        preview_call('live', 'incoming', 'completed', account=account,
                     local_uri=local_uri, remote_uri=remote_uri,
                     call_id=call_id, history_id=controller.history_id,
                     media_type=media_type, summary="Incoming Call",
                     # locals(): duration is only bound on some branches above
                     duration=locals().get('duration'))
        self.add_to_chat_history(controller.history_id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id=call_id, record=record)
        self.publish_call_record(account, record)
        NotificationCenter().post_notification('AudioCallLoggedToHistory', sender=self, data=NotificationData(direction='incoming', missed=False, history_entry=False, remote_party=format_identity_to_string(controller.target_uri), local_party=local_uri if account is not BonjourAccount() else 'bonjour@local', check_contact=True))

        NotificationCenter().post_notification('SIPSessionLoggedToHistory', sender=self)

    def log_incoming_session_answered_elsewhere(self, controller, data):
        # Calls group step 1: proof the hook fired at all, before any
        # media-type guard. The detailed preview follows further down,
        # but only for audio sessions.
        BlinkLogger().log_debug('[cdr] hook %s %s streams=%s' %
                               ('incoming', 'answered-elsewhere', ','.join(getattr(data, 'streams', ()) or ('-',))))
        account = controller.account
        media_type = ",".join(data.streams)
        participants = ",".join(data.participants)
        local_uri = 'bonjour@local' if account is BonjourAccount() else format_identity_to_string(account)
        remote_uri = format_identity_to_string(controller.target_uri).lower() if account is not BonjourAccount() else controller.device_id
        focus = "1" if data.focus else "0"
        failure_reason = 'Answered elsewhere'
        call_id = data.call_id if data.call_id is not None else str(uuid.uuid1())
        from_tag = data.from_tag if data.from_tag is not None else ''
        to_tag = data.to_tag if data.to_tag is not None else ''

        self.add_to_session_history(controller.history_id, media_type, 'incoming', 'completed', failure_reason, local_to_utc(data.timestamp), local_to_utc(data.timestamp), 0, local_uri, remote_uri, focus, participants, call_id, from_tag, to_tag, controller.answering_machine_filename, json.dumps(controller.encryption), controller.display_name or '', controller.device_id or '', str(controller.target_uri))

        if 'audio' in data.streams:
            # A missed call, not an answered-elsewhere one. This device knows
            # only that it stopped ringing -- not the duration, and not which
            # device took it, if any did. The device that answered publishes
            # the record that says so, and it merges onto this row and turns
            # it into "Answered on another device (2:17)". Claiming it here
            # would be a row with no duration that can never gain one.
            message = 'Missed call'
            record = build_call_record(call_id, 'incoming', 'missed', duration=0,
                                       remote_party=remote_uri,
                                       display_name=controller.display_name or '',
                                       start_time=local_to_utc(data.timestamp),
                                       stop_time=local_to_utc(data.timestamp),
                                       media=data.streams, from_tag=from_tag, to_tag=to_tag,
                                       local=self.call_local_block(controller, data.streams))
            media_type = dominant_media(data.streams)
            local_uri = local_uri
            remote_uri = remote_uri
            direction = 'incoming'
            status = 'delivered'
            cpim_from = data.target_uri
            cpim_to = local_uri
            timestamp = str(ISOTimestamp.now())

            # Read-only Calls group preview -- logs only, writes nothing.
            # See docs/PSTN-CALLS-GROUP.md; preview_call lives in HistoryManager.
            preview_call('live', 'incoming', 'answered-elsewhere', account=account,
                         local_uri=local_uri, remote_uri=remote_uri,
                         call_id=call_id, history_id=controller.history_id,
                         media_type=media_type, summary="Incoming Audio Call - answered elsewhere")
            self.add_to_chat_history(controller.history_id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id=call_id, record=record)
            NotificationCenter().post_notification('AudioCallLoggedToHistory', sender=self, data=NotificationData(direction='incoming', missed=False, history_entry=False, remote_party=format_identity_to_string(controller.target_uri), local_party=local_uri if account is not BonjourAccount() else 'bonjour@local', check_contact=True))
        NotificationCenter().post_notification('SIPSessionLoggedToHistory', sender=self)

    def log_outgoing_session_failed(self, controller, data):
        # Calls group step 1: proof the hook fired at all, before any
        # media-type guard. The detailed preview follows further down,
        # but only for audio sessions.
        BlinkLogger().log_debug('[cdr] hook %s %s streams=%s' %
                               ('outgoing', 'failed', ','.join(getattr(data, 'streams', ()) or ('-',))))
        account = controller.account
        media_type = ",".join(data.streams)
        participants = ",".join(data.participants)
        focus = "1" if data.focus else "0"
        local_uri = 'bonjour@local' if account is BonjourAccount() else format_identity_to_string(account)
        remote_uri = format_identity_to_string(controller.target_uri).lower() if account is not BonjourAccount() else controller.device_id
        self.redial_uri = format_identity_to_string(controller.target_uri, check_contact=True, format='full')
        failure_reason = '%s (%s)' % (data.reason or data.failure_reason, data.code)
        call_id = data.call_id if data.call_id is not None else str(uuid.uuid1())
        from_tag = data.from_tag if data.from_tag is not None else ''
        to_tag = data.to_tag if data.to_tag is not None else ''

        self.add_to_session_history(controller.history_id, media_type, 'outgoing', 'failed', failure_reason, local_to_utc(data.timestamp), local_to_utc(data.timestamp), 0, local_uri, remote_uri, focus, participants, call_id, from_tag, to_tag, controller.answering_machine_filename, json.dumps(controller.encryption), controller.display_name or '', controller.device_id or '', str(controller.target_uri))

        if 'audio' in data.streams:
            message = 'Call failed'
            record = build_call_record(call_id, 'outgoing', 'failed', duration=0,
                                       status=data.code,
                                       reason=data.reason or data.failure_reason,
                                       remote_party=remote_uri,
                                       display_name=controller.display_name or '',
                                       start_time=local_to_utc(data.timestamp),
                                       stop_time=local_to_utc(data.timestamp),
                                       media=data.streams, from_tag=from_tag, to_tag=to_tag,
                                       local=self.call_local_block(controller, data.streams))
            media_type = dominant_media(data.streams)
            local_uri = local_uri
            remote_uri = remote_uri
            # This call was placed from here. It used to be logged as
            # 'incoming' -- so every outgoing call in every conversation
            # read as one received, and the session row and the chat row
            # disagreed with each other about the same call.
            direction = 'outgoing'
            status = 'delivered'
            # From me, to them: the other way round for an outgoing call.
            cpim_from = local_uri
            cpim_to = data.target_uri
            timestamp = str(ISOTimestamp.now())

            # Read-only Calls group preview -- logs only, writes nothing.
            # See docs/PSTN-CALLS-GROUP.md; preview_call lives in HistoryManager.
            preview_call('live', 'outgoing', 'failed', account=account,
                         local_uri=local_uri, remote_uri=remote_uri,
                         call_id=call_id, history_id=controller.history_id,
                         media_type=media_type, summary='Failed Outgoing Call: %s (%s)' % (data.reason or data.failure_reason, data.code))
            self.add_to_chat_history(controller.history_id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id=call_id, record=record)
            self.publish_call_record(account, record)
            NotificationCenter().post_notification('AudioCallLoggedToHistory', sender=self, data=NotificationData(direction='outgoing', missed=False, history_entry=False, remote_party=format_identity_to_string(controller.target_uri), local_party=local_uri if account is not BonjourAccount() else 'bonjour@local', check_contact=True))
        NotificationCenter().post_notification('SIPSessionLoggedToHistory', sender=self)

    def log_outgoing_session_cancelled(self, controller, data):
        # Calls group step 1: proof the hook fired at all, before any
        # media-type guard. The detailed preview follows further down,
        # but only for audio sessions.
        BlinkLogger().log_debug('[cdr] hook %s %s streams=%s' %
                               ('outgoing', 'cancelled', ','.join(getattr(data, 'streams', ()) or ('-',))))
        account = controller.account
        self.redial_uri = controller.target_uri
        media_type = ",".join(data.streams)
        participants = ",".join(data.participants)
        focus = "1" if data.focus else "0"
        local_uri = 'bonjour@local' if account is BonjourAccount() else format_identity_to_string(account)
        remote_uri = format_identity_to_string(controller.target_uri).lower() if account is not BonjourAccount() else controller.device_id
        self.redial_uri = format_identity_to_string(controller.target_uri, check_contact=True, format='full')
        failure_reason = ''
        call_id = data.call_id if data.call_id is not None else str(uuid.uuid1())
        from_tag = data.from_tag if data.from_tag is not None else ''
        to_tag = data.to_tag if data.to_tag is not None else ''

        self.add_to_session_history(controller.history_id, media_type, 'outgoing', 'cancelled', failure_reason, local_to_utc(data.timestamp), local_to_utc(data.timestamp), 0, local_uri, remote_uri, focus, participants, call_id, from_tag, to_tag, controller.answering_machine_filename, json.dumps(controller.encryption), controller.display_name or '', controller.device_id or '', str(controller.target_uri))

        if 'audio' in data.streams:
            message = 'Cancelled call'
            record = build_call_record(call_id, 'outgoing', 'cancelled', duration=0,
                                       status=getattr(data, 'code', None),
                                       remote_party=remote_uri,
                                       display_name=controller.display_name or '',
                                       start_time=local_to_utc(data.timestamp),
                                       stop_time=local_to_utc(data.timestamp),
                                       media=data.streams, from_tag=from_tag, to_tag=to_tag,
                                       local=self.call_local_block(controller, data.streams))
            media_type = dominant_media(data.streams)
            # This call was placed from here. It used to be logged as
            # 'incoming' -- so every outgoing call in every conversation
            # read as one received, and the session row and the chat row
            # disagreed with each other about the same call.
            direction = 'outgoing'
            status = 'delivered'
            # From me, to them: the other way round for an outgoing call.
            cpim_from = local_uri
            cpim_to = data.target_uri
            timestamp = str(ISOTimestamp.now())

            # Read-only Calls group preview -- logs only, writes nothing.
            # See docs/PSTN-CALLS-GROUP.md; preview_call lives in HistoryManager.
            preview_call('live', 'outgoing', 'cancelled', account=account,
                         local_uri=local_uri, remote_uri=remote_uri,
                         call_id=call_id, history_id=controller.history_id,
                         media_type=media_type, summary="Cancelled Outgoing Call")
            self.add_to_chat_history(controller.history_id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id=call_id, record=record)
            self.publish_call_record(account, record)
            NotificationCenter().post_notification('AudioCallLoggedToHistory', sender=self, data=NotificationData(direction='outgoing', missed=False, history_entry=False, remote_party=format_identity_to_string(controller.target_uri), local_party=local_uri if account is not BonjourAccount() else 'bonjour@local', check_contact=True))
        NotificationCenter().post_notification('SIPSessionLoggedToHistory', sender=self)

    def log_outgoing_session_ended(self, controller, data):
        # Calls group step 1: proof the hook fired at all, before any
        # media-type guard. The detailed preview follows further down,
        # but only for audio sessions.
        BlinkLogger().log_debug('[cdr] hook %s %s streams=%s' %
                               ('outgoing', 'completed', ','.join(getattr(data, 'streams', ()) or ('-',))))
        if not controller.session:
            return

        account = controller.account
        session = controller.session
        media_type = ",".join(data.streams)
        participants = ",".join(data.participants)
        focus = "1" if data.focus else "0"
        local_uri = 'bonjour@local' if account is BonjourAccount() else format_identity_to_string(account)
        remote_uri = format_identity_to_string(controller.target_uri).lower() if account is not BonjourAccount() else controller.device_id
        self.redial_uri = format_identity_to_string(controller.target_uri, check_contact=True, format='full')
        # This call was placed from here. It used to be logged as
        # 'incoming' -- so every outgoing call in every conversation
        # read as one received, and the session row and the chat row
        # disagreed with each other about the same call.
        direction = 'outgoing'
        status = 'delivered'
        failure_reason = ''
        call_id = data.call_id if data.call_id is not None else str(uuid.uuid1())
        from_tag = data.from_tag if data.from_tag is not None else ''
        to_tag = data.to_tag if data.to_tag is not None else ''

        if session.start_time is None and session.end_time is not None:
            # Session could have ended before it was completely started
            session.start_time = session.end_time

        try:
            duration = session.end_time - session.start_time
        except TypeError:
            seconds = 0
            session.end_time = ISOTimestamp.now()
            session.start_time = ISOTimestamp.now()
        else:
            seconds = duration.seconds

        self.add_to_session_history(controller.history_id, media_type, 'outgoing', 'completed', failure_reason, local_to_utc(session.start_time), local_to_utc(session.end_time), seconds, local_uri, remote_uri, focus, participants, call_id, from_tag, to_tag, controller.answering_machine_filename, json.dumps(controller.encryption), controller.display_name or '', controller.device_id or '', str(controller.target_uri))

        if 'audio' in data.streams:
            duration = self.get_printed_duration(session.start_time, session.end_time)
            message = 'Outgoing call'
            record = build_call_record(call_id, 'outgoing', 'completed', duration=seconds,
                                       remote_party=remote_uri,
                                       display_name=controller.display_name or '',
                                       start_time=local_to_utc(session.start_time),
                                       stop_time=local_to_utc(session.end_time),
                                       media=data.streams, from_tag=from_tag, to_tag=to_tag,
                                       local=self.call_local_block(controller, data.streams))
            media_type = dominant_media(data.streams)
            # From me, to them: the other way round for an outgoing call.
            cpim_from = local_uri
            cpim_to = data.target_uri
            timestamp = str(ISOTimestamp.now())

            # Read-only Calls group preview -- logs only, writes nothing.
            # See docs/PSTN-CALLS-GROUP.md; preview_call lives in HistoryManager.
            preview_call('live', 'outgoing', 'completed', account=account,
                         local_uri=local_uri, remote_uri=remote_uri,
                         call_id=call_id, history_id=controller.history_id,
                         media_type=media_type, summary="Outgoing Call",
                         # locals(): duration is only bound on some branches above
                         duration=locals().get('duration'))
            self.add_to_chat_history(controller.history_id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id=call_id, record=record)
            self.publish_call_record(account, record)
            NotificationCenter().post_notification('AudioCallLoggedToHistory', sender=self, data=NotificationData(direction='outgoing', missed=False, history_entry=False, remote_party=format_identity_to_string(controller.target_uri), local_party=local_uri if account is not BonjourAccount() else 'bonjour@local', check_contact=True))
        NotificationCenter().post_notification('SIPSessionLoggedToHistory', sender=self)

    def publish_call_record(self, account, record):
        """Tell this account's other devices about a call.

        Sent to our own address, so it reaches every device registered for
        it and the server journals it for the ones that are offline. The
        record travels as the message body: the wire has no side band for
        metadata, and the reader parses a JSON body for exactly this.

        WHAT is published follows from who knows what. An outgoing call is
        published whatever became of it -- no other device knows it happened
        at all, so even a call that failed is news. An incoming call is
        published only when THIS device answered it: a device that merely
        heard the phone ring knows nothing the others do not, and the
        missed calls it would report are the server's to report later.

        Bonjour is excluded: link-local has no account to send to.
        """
        if account is None or account is BonjourAccount():
            return
        if not record or not record.get('sessionId'):
            return

        direction = str(record.get('direction') or '')
        if direction == 'incoming' and not (record.get('duration') or 0) > 0:
            return
        if direction not in ('incoming', 'outgoing'):
            return

        try:
            from SMSWindowManager import SMSWindowManager
            SMSWindowManager().sendMessage(account, json.dumps(record), CALL_CONTENT_TYPE)
            BlinkLogger().log_info('[cdr] published %s %s call %s to the other '
                                   'devices of %s'
                                   % (direction, record.get('outcome'),
                                      record.get('sessionId'), account.id))
        except Exception as e:
            # A call that is stored but not replicated is a smaller problem
            # than a call that is neither, so this never propagates.
            BlinkLogger().log_error('[cdr] cannot publish call %s: %s'
                                    % (record.get('sessionId'), e))

    def call_local_block(self, controller, streams):
        """The `local` half of a record: what this device knows and the proxy
        does not -- the streams actually negotiated and how each was secured.
        """
        encryption = {}
        try:
            for key, value in (controller.encryption or {}).items():
                try:
                    entry = {'type': value['type']}
                except (KeyError, TypeError):
                    continue
                try:
                    entry['verified'] = value['verified'] == 'yes'
                except (KeyError, TypeError):
                    pass
                encryption[key] = entry
        except Exception:
            encryption = {}

        local = {'streams': list(streams or ())}
        if encryption:
            local['encryption'] = encryption

        # Only streams that actually carried media have a codec; a call that
        # never connected has none, and the key is left out.
        codecs = {}
        for stream_type, entry in (getattr(controller, 'codecs', None) or {}).items():
            if isinstance(entry, dict) and entry.get('name'):
                codecs[stream_type] = dict(entry)
        if codecs:
            local['codecs'] = codecs

        # Both ends' User-Agent. The remote one comes from the INVITE (incoming)
        # or the provisional/final response's User-Agent or Server header
        # (outgoing); sipsimple keeps the invitation after the session ends.
        user_agents = {}
        try:
            user_agents['local'] = str(SIPSimpleSettings().user_agent or '')
        except Exception:
            pass
        try:
            remote_ua = controller.session.remote_user_agent
        except Exception:
            remote_ua = None
        if remote_ua:
            user_agents['remote'] = str(remote_ua)
        user_agents = {k: v for k, v in user_agents.items() if v}
        if user_agents:
            local['userAgents'] = user_agents

        # THIS device, not the far end. controller.device_id is the contact's
        # id -- for a Bonjour neighbour it is literally what gets stored as
        # remote_uri -- so putting it here labelled the far end as the device
        # that took the call. What the field means is "which of my devices
        # was this", which is settings.instance_id: the same value the
        # addressbook tick uses to tell our own devices apart.
        # bare_instance_id, not the raw setting: it is a "urn:uuid:<uuid>"
        # URN, and a device id that appears in two spellings is two devices
        # to anything comparing records across them. Imported here rather
        # than at module scope -- SMSWindowManager reaches back into this
        # module, and this is called once per call.
        try:
            from SMSWindowManager import bare_instance_id
            instance_id = bare_instance_id(SIPSimpleSettings().instance_id)
        except Exception:
            instance_id = None
        if instance_id:
            local['deviceId'] = instance_id
        return local

    def get_printed_duration(self, start_time, end_time):
        duration = end_time - start_time
        if (duration.days > 0 or duration.seconds > 0):
            duration_print = ""
            if duration.days > 0 or duration.seconds > 3600:
                duration_print  += "%i hours, " % (duration.days*24 + duration.seconds/3600)
            seconds = duration.seconds % 3600
            duration_print += "%02i:%02i" % (seconds/60, seconds%60)
        else:
            duration_print = "00:00"

        return duration_print

    # Bonjour rows carry no SIP identity: local_uri is the link-local
    # constant and remote_uri is a device id, or None. Canonicalising either
    # would turn a None into '' and rewrite a uuid, so they are left alone.
    BONJOUR_LOCAL_URI = 'bonjour@local'

    def canonical_call_uris(self, local_uri, remote_uri):
        """(local, remote) as they should be WRITTEN to history.

        One spelling per party, so that a call recorded live and the same
        call replayed from the server history produce the same row key. The
        live path used to store what was dialled ('00318008185@sylk.link')
        and the server path what the CDR reported ('+318008185@sylk.link' or
        a bare '0031646630425'), which filed one contact's calls under up to
        four different remote_uri values.
        """
        if local_uri == self.BONJOUR_LOCAL_URI or remote_uri is None:
            return local_uri, remote_uri

        account = None
        try:
            if local_uri and AccountManager().has_account(local_uri):
                account = AccountManager().get_account(local_uri)
        except Exception:
            account = None

        try:
            return canonical_pstn_uri(local_uri, account), canonical_pstn_uri(remote_uri, account)
        except Exception as e:
            BlinkLogger().log_error('Cannot canonicalise %s/%s: %s' % (local_uri, remote_uri, e))
            return local_uri, remote_uri

    def add_to_session_history(self, id, media_type, direction, status, failure_reason, start_time, end_time, duration, local_uri, remote_uri, remote_focus, participants, call_id, from_tag, to_tag, answering_machine_filename, encryption='', display_name='', device_id='', remote_full_uri=''):
        local_uri, remote_uri = self.canonical_call_uris(local_uri, remote_uri)
        return SessionHistory().add_entry(id, media_type, direction, status, failure_reason, start_time, end_time, duration, local_uri, remote_uri, remote_focus, participants, call_id, from_tag, to_tag, answering_machine_filename, encryption, display_name, device_id, remote_full_uri)

    def add_to_chat_history(self, id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id='', record=None):
        """Write a call to the conversation.

        With a `record` the row is a call detail record: the message id is
        the call's own id, so the same call observed here and replayed from
        the server history is one row that the two views merge into, and the
        body is a plain-text line synthesized from the record rather than a
        paragraph of generated HTML.

        Without one it is the legacy shape -- a recording, a transfer, a
        presence note -- stored as 'html' under a uuid, exactly as before.
        """
        local_uri, remote_uri = self.canonical_call_uris(local_uri, remote_uri)

        if record is None:
            return ChatHistory().add_message(id, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, "html", "0", status, call_id=call_id)

        # The record's remote party is the row's, canonicalised: the two are
        # read together and a record naming a spelling the column does not
        # hold is the fork this whole change exists to close.
        if remote_uri:
            record = dict(record, remoteParty=remote_uri)

        # The call id, or the uuid when there is none to key on -- a call
        # without one cannot be deduplicated and must not collide with the
        # next one that also has none.
        msgid = record.get('sessionId') or call_id or id
        body = call_summary(record) or message
        stored = ChatHistory().add_message(msgid, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, body, CALL_CONTENT_TYPE, "0", status, call_id=call_id, metadata=json.dumps(record))
        self.draw_call_in_conversation(local_uri, remote_uri, record)
        return stored

    def draw_call_in_conversation(self, local_uri, remote_uri, record):
        """Put a call we just observed into its conversation, if it is open.

        Nothing else does: the loggers write the row and stop, so a call
        the user had just finished was missing from the transcript in front
        of them until the window was closed and opened again. Best effort
        by design -- the row is the record of the call, and a view that
        cannot be reached is not a reason to fail the write above.
        """
        try:
            account = (AccountManager().get_account(local_uri)
                       if local_uri and AccountManager().has_account(local_uri)
                       else None)
            if account is None:
                return
            from SMSWindowManager import SMSWindowManager
            SMSWindowManager().drawCallRecord(account, remote_uri, record)
        except Exception as e:
            BlinkLogger().log_debug('Cannot draw call %s in its conversation: %s'
                                    % (record.get('sessionId'), e))

    @run_in_green_thread
    def get_redial_uri_from_history(self):
        results = SessionHistory().get_entries(direction='outgoing', count=1)
        try:
            session_info = results[0]
        except IndexError:
            pass
        else:
            target_uri, display_name, full_uri, fancy_uri = sipuri_components_from_string(session_info.remote_uri)
            self.redial_uri = fancy_uri

    def send_files_to_contact(self, account, contact_uri, filenames, route=None,
                              instance_id=None, transfer_id=None):
        """Send files by the road the caller names. MSRP unless told otherwise.

        `route` is 'web' only when something has decided an upload is
        right -- today that is the contact-list drop, which works it out
        in sendDroppedFiles and asks the user when it is a real choice.

        The default is deliberately MSRP rather than "work it out here".
        Most callers of this are in-session sends -- a file dropped on a
        chat, video or audio window -- where an MSRP transfer inside the
        session the user is already in IS the intent, and quietly turning
        those into uploads because a pane happened to be open elsewhere
        would be a change nobody asked for.
        """
        if route == 'web' \
                and self.upload_files_to_contact(account, contact_uri, filenames):
            # Taken before the File Transfers window is opened below: an
            # upload is a message in the conversation, and raising a
            # transfer window over it announces the wrong thing.
            return

        if not self.isMediaTypeSupported('file-transfer'):
            return

        if account is not BonjourAccount():
            # A Bonjour transfer is a message in its conversation, drawn as
            # a bubble with its own progress: raising this window as well
            # takes the user somewhere they did not ask to go to be told
            # something they can already see.
            NSApp.delegate().contactsWindowController.showFileTransfers_(None)
        target_uri = normalize_sip_uri_for_outgoing_session(contact_uri, AccountManager().default_account)

        for file in filenames:
            if os.path.isdir(file):
                zipped = zip_folder_for_transfer(file)
                if zipped is None:
                    continue
                file = zipped

            try:
                # Only when one file is going: the id names THIS transfer,
                # and handing the same one to a batch would file them all
                # as the same thing at the other end.
                xfer = OutgoingPushFileTransferHandler(
                    account, target_uri, file,
                    transfer_id=transfer_id if len(filenames) == 1 else None)
                if instance_id:
                    # Told, not guessed. The handler works the neighbour out
                    # from the address it is sending to, and a conversation
                    # restored from history is addressed by a loopback
                    # placeholder -- so the transfer was filed under
                    # "3hrFTeWg@127.0.0.1" instead of under the neighbour.
                    # The caller is the conversation and knows exactly who
                    # this is.
                    xfer.remote_device_id = instance_id
                xfer.start()
            except Exception as exc:
                BlinkLogger().log_error("Error while attempting to transfer file %s: %s" % (file, exc))

    def account_can_upload(self, account):
        """Whether this account has anywhere to upload to.

        The file transfer URL SylkServer hands out after registration. A
        Bonjour neighbour or a plain SIP proxy has none, and for those
        MSRP is not a fallback but the only road there is.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            return bool(SMSWindowManager().fileTransferBaseURL(account))
        except Exception as exc:
            BlinkLogger().log_debug("Cannot tell whether %s can upload: %s" % (account, exc))
            return False

    def last_message_time(self, contact_uri):
        """When we last exchanged a message with this address, or None.

        Read from the conversation index SMSWindowManager keeps in memory
        -- seeded once from history and kept current as messages arrive --
        rather than from a query. This is asked while a drag hovers, which
        is many times a second, and ChatHistory answers through block_on,
        which parks the calling thread.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            return SMSWindowManager().lastMessageTimeForURI(str(contact_uri))
        except Exception as exc:
            BlinkLogger().log_debug("Cannot read the message history of %s: %s"
                                    % (contact_uri, exc))
            return None

    def upload_address(self, account, addresses):
        """Which of a contact's addresses an upload should go to, or None.

        The one we last exchanged messages with. A contact with several
        addresses is not a question worth asking here: an upload goes to
        a conversation, and the conversation this person is having is the
        one with messages in it. Asking "which address?" when the answer
        is sitting in the history is a dialog that exists to be dismissed.

        Doubles as the "can we upload to this contact at all" test, and
        deliberately so -- whether an upload is possible and where it
        would go are the same question, and two predicates that have to
        agree with each other is one more than is needed.

        None when the account has nowhere to upload to, or when no address
        has any history: there is then no evidence this contact is
        reachable that way, and an upload would sit on the server
        unfetched, look sent, and never arrive. MSRP at least fails in
        front of the user.
        """
        if not self.account_can_upload(account):
            return None
        known = [(self.last_message_time(address), address) for address in addresses]
        known = [pair for pair in known if pair[0] is not None]
        if not known:
            return None
        known.sort(key=lambda pair: pair[0])
        chosen = known[-1][1]
        if len(known) > 1:
            BlinkLogger().log_info("Uploading to %s: the most recently messaged of "
                                   "%d addresses" % (chosen, len(known)))
        return chosen

    def upload_files_to_contact(self, account, contact_uri, filenames):
        """Send dropped files as messages. True if they were taken.

        Opens the conversation and hands it the files, which is what makes
        this an upload rather than a session: the transfer becomes a bubble
        the recipient can fetch whenever they next open the app, instead of
        an MSRP session that needs them online and answering now.

        Returns False rather than raising for every reason it cannot go
        this way, so the caller falls back to MSRP and a drop never ends
        in nothing happening.
        """
        # Only "is there anywhere to upload to". Whether this contact
        # SHOULD be reached that way was settled by the caller -- by the
        # user picking Web Upload from the menu, or by upload_address.
        if not self.account_can_upload(account):
            return False
        return self.send_files_to_conversation(account, contact_uri, filenames)

    def send_files_to_conversation(self, account, contact_uri, filenames, instance_id=None):
        """Hand dropped files to the conversation. True if they were taken.

        What makes a dropped file a MESSAGE rather than a bare transfer:
        the conversation builds the application/sylk-file-transfer envelope,
        files its own copy, draws the bubble and writes the history row, and
        it is the conversation that knows whether this account uploads or
        offers the file directly.

        The upload path has always come through here. A Bonjour drop went
        straight to an MSRP session instead and left nothing behind -- no
        bubble, no row, nothing in the conversation to show a file had been
        sent -- which is the whole reason this is a method of its own now.

        instance_id addresses a Bonjour neighbour, who has no address that
        stays theirs between sessions.

        Returns False rather than raising for every reason it cannot go
        this way, so a caller can fall back and a drop never ends in
        nothing happening.
        """
        if not filenames:
            return False

        # Folders are compressed exactly as the MSRP path compresses them
        # -- same helper, same .tmp_file_transfers folder. A dropped folder
        # has to become one file either way, and having the two paths
        # disagree about how would be a difference nobody asked for.
        paths = []
        for name in filenames:
            if os.path.isdir(name):
                zipped = zip_folder_for_transfer(name)
                if zipped is not None:
                    paths.append(zipped)
            elif os.path.isfile(name):
                paths.append(name)
        if not paths:
            return False

        try:
            import SMSWindowManager as SMSWindowManagerModule
            target_uri = normalize_sip_uri_for_outgoing_session(contact_uri, account)
            if not target_uri:
                return False
            # focusTab: the drop opens the conversation it is landing in,
            # which is where the transfer bubble is about to appear.
            # note_new_message off: that flag raises an unread marker, and
            # this is the user's own outgoing file, not mail arriving.
            viewer = SMSWindowManagerModule.SMSWindowManager().getWindow(
                target_uri, '', account, focusTab=True, note_new_message=False,
                instance_id=instance_id)
        except Exception as exc:
            BlinkLogger().log_error("Cannot open a conversation with %s to upload to: %s"
                                    % (contact_uri, exc))
            return False

        if viewer is None or not hasattr(viewer, 'sendFiles'):
            return False

        try:
            sent = viewer.sendFiles(paths)
        except Exception as exc:
            BlinkLogger().log_error("Cannot upload to %s: %s" % (contact_uri, exc))
            return False

        BlinkLogger().log_info("Sent %d of %d dropped file(s) to %s"
                               % (sent or 0, len(paths), instance_id or contact_uri))
        # Taken either way. A file the conversation refused has already had
        # its reason shown in the transcript, and falling through to MSRP
        # would send it a second time by another road.
        return True

    @run_in_gui_thread
    def show_web_alert_page(self, session):
        # open web page with caller information
        if not NSApp.delegate().external_alert_enabled:
            return

        try:
            session_controller = next((controller for controller in self.sessionControllers if controller.session == session))
        except StopIteration:
            return

        if session.account is not BonjourAccount() and session.account.web_alert.alert_url:
            url = str(session.account.web_alert.alert_url)

            replace_caller = urllib.parse.urlencode({'x:': '%s@%s' % (session.remote_identity.uri.user, session.remote_identity.uri.host)})
            caller_key = replace_caller[5:]
            url = url.replace('$caller_party', caller_key)

            replace_username = urllib.parse.urlencode({'x:': '%s' % session.remote_identity.uri.user})
            url = url.replace('$caller_username', replace_username[5:])

            replace_account = urllib.parse.urlencode({'x:': '%s' % session.account.id})
            url = url.replace('$called_party', replace_account[5:])

            settings = SIPSimpleSettings()

            if settings.gui.use_default_web_browser_for_alerts or not url.startswith('http'):
                session_controller.log_info("Opening Alert URL %s"% url)
                NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(url))
            else:
                session_controller.log_info("Opening Alert URL %s"% url)
                if caller_key not in SIPManager()._delegate.accountSettingsPanels:
                    SIPManager()._delegate.accountSettingsPanels[caller_key] = AccountSettings.createWithOwner_(self)
                SIPManager()._delegate.accountSettingsPanels[caller_key].showIncomingCall(session, url)

    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        try:
            handler(notification.sender, notification.data)
        except Exception:
            BlinkLogger().log_error(traceback.format_exc())

    def _NH_SIPApplicationDidStart(self, sender, data):
        self.ringer = Ringer(self)
        self.get_redial_uri_from_history()

    def _NH_BlinkShouldTerminate(self, sender, data):
        self.closeAllSessions()

    def _NH_SIPApplicationWillEnd(self, sender, data):
        self.ringer.stop()

    def _NH_SIPSessionDidFail(self, session, data):
        self.incomingSessions.discard(session)
        if self.pause_music:
            if not self.activeAudioStreams and not self.incomingSessions:
                MusicApplications().resume()

    def _NH_SIPSessionDidStart(self, session, data):
        self.incomingSessions.discard(session)
        if self.pause_music:
            if all(stream.type != 'audio' for stream in data.streams):
                if not self.activeAudioStreams and not self.incomingSessions:
                    MusicApplications().resume()

        if session.direction == 'incoming':
            if session.account is not BonjourAccount() and session.account.web_alert.show_alert_page_after_connect:
                self.show_web_alert_page(session)

    def _NH_SIPSessionDidEnd(self, session, data):
        if self.pause_music:
            self.incomingSessions.discard(session)
            if not self.activeAudioStreams and not self.incomingSessions:
                MusicApplications().resume()

    def _NH_SIPSessionNewProposal(self, session, data):
        if self.pause_music:
            if any(stream.type == 'audio' for stream in data.proposed_streams):
                MusicApplications().resume()

    def _NH_SIPSessionProposalRejected(self, session, data):
        if self.pause_music:
            if any(stream.type == 'audio' for stream in data.proposed_streams):
                if not self.activeAudioStreams and not self.incomingSessions:
                    MusicApplications().resume()

    def _NH_MediaStreamDidInitialize(self, stream, data):
        if stream.type == 'audio':
            self.activeAudioStreams.add(stream)

    def _NH_SystemWillSleep(self, sender, data):
        self.notification_center.remove_observer(self, name='SIPSessionNewIncoming')

    def _NH_SystemDidWakeUpFromSleep(self, sender, data):
        self.notification_center.add_observer(self, name='SIPSessionNewIncoming')

    def _NH_MediaStreamDidEnd(self, stream, data):
        if self.pause_music:
            if stream.type == "audio":
                self.activeAudioStreams.discard(stream)
                # TODO: check if session has other streams and if yes, resume itunes
                # in case of session ends, resume is handled by the Session Controller
                if not self.activeAudioStreams and not self.incomingSessions:
                    MusicApplications().resume()

    def _NH_MediaStreamDidFail(self, stream, data):
        if self.pause_music:
            if stream.type == "audio":
                self.activeAudioStreams.discard(stream)
                if not self.activeAudioStreams and not self.incomingSessions:
                    MusicApplications().resume()


    def _NH_SIPSessionNewIncoming(self, session, data):
        match_contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(session.remote_identity.uri, exact_match=True)
        streams = [stream for stream in data.streams if self.isProposedMediaTypeSupported([stream], session)]
        stream_type_list = list(set(stream.type for stream in streams))
        caller_name = match_contact.name if match_contact else format_identity_to_string(session.remote_identity)

        if data.streams and not streams:
            BlinkLogger().log_info("Rejecting session for unsupported media type")
            nc_title = 'Incompatible Media'
            nc_body = 'Call from %s refused' % caller_name
            NSApp.delegate().gui_notify(nc_title, nc_body, subtitle=caller_name)
            try:
                session.reject(488)
            except IllegalStateError as e:
                BlinkLogger().log_error(e)
            return
        elif not streams:
            # Handle initial INVITE with no SDP, offer audio
            streams = [AudioStream()]

        # A blocked party never rings. Before any account setting, and for
        # every media type -- somebody you have blocked should not be able to
        # reach you by starting a chat either.
        #
        # "Blocked" is membership of the Blocked group, which is how sylk
        # mobile blocks and now replicates here carrying kind='blocked'.
        #
        # This used to test `presence.policy == 'deny'` instead. A presence
        # policy answers "may they see whether I am available"; it must not
        # answer "may they ring me". The two are separate lists that happen to
        # share the word "blocked", and conflating them meant you could not
        # take a call from somebody whose availability you had chosen not to
        # publish.
        if is_blocked_party(session.remote_identity.uri):
            BlinkLogger().log_info("Rejecting session from blocked contact %s" % caller_name)
            try:
                session.reject(603)
            except IllegalStateError as e:
                BlinkLogger().log_error(e)
            nc_title = 'Blocked Contact Rejected'
            nc_body = 'Call from %s refused' % caller_name
            NSApp.delegate().gui_notify(nc_title, nc_body, subtitle=caller_name)
            return

        # Somebody blocked the old way -- a presence policy of 'deny' -- is no
        # longer rejected by it. Say so rather than letting the call through in
        # silence: to this user they are blocked, and they are about to ring.
        # The fix is to put them in the Blocked group, and this names them.
        if (match_contact is not None and isinstance(match_contact, BlinkPresenceContact)
                and str(getattr(match_contact.contact.presence, 'policy', '') or '') == 'deny'):
            BlinkLogger().log_info(
                "%s has presence policy 'deny' but is not in the Blocked group, so the call "
                "is being allowed. A presence policy no longer rejects calls -- add them to "
                "the Blocked group to stop them calling." % caller_name)

        if self.dndSessions:
            nc_title = 'Call Rejected'
            nc_body = 'Do not disturb until done with other calls'
            NSApp.delegate().gui_notify(nc_title, nc_body, subtitle=caller_name)
            BlinkLogger().log_info("Rejecting call until we finish existing calls")
            try:
                session.reject(600)
            except IllegalStateError as e:
                BlinkLogger().log_error(e)
            return

        # if call waiting is disabled and we have audio calls reject with busy
        hasAudio = any(sess.hasStreamOfType("audio") for sess in self.sessionControllers)
        if 'audio' in stream_type_list and hasAudio and session.account is not BonjourAccount() and session.account.audio.call_waiting is False:
            BlinkLogger().log_info("Refusing audio call from %s because we are busy and call waiting is disabled" % format_identity_to_string(session.remote_identity))
            try:
                session.reject(486)
            except IllegalStateError as e:
                BlinkLogger().log_error(e)
            return

        if 'audio' in stream_type_list and session.account is not BonjourAccount():
            if session.account.audio.do_not_disturb or SIPSimpleSettings().audio.do_not_disturb:     # the account's, or Blink's (the bell)
                nc_title = 'Do Not Disturb'
                nc_body = 'Call refused with code %s' % session.account.sip.do_not_disturb_code
                NSApp.delegate().gui_notify(nc_title, nc_body, subtitle=caller_name)
                BlinkLogger().log_info("Refusing audio call from %s because do not disturb is enabled" % caller_name)
                try:
                    session.reject(session.account.sip.do_not_disturb_code, 'Do Not Disturb')
                except IllegalStateError as e:
                    BlinkLogger().log_error(e)
                return

            if session.account.audio.reject_anonymous:
                if session.remote_identity.uri.user.lower() in ('anonymous', 'unknown', 'unavailable'):
                    nc_title = 'Anonymous Call Rejected'
                    nc_body = 'Call refused'
                    NSApp.delegate().gui_notify(nc_title, nc_body, subtitle=None)
                    BlinkLogger().log_info("Rejecting audio call from anonymous caller")
                    try:
                        session.reject(603)  # todo: an alternative to this is 433 "Anonymity Disallowed" (see RFC 5079), but is not a global reject code and is not present in sipsimple -Dan
                    except IllegalStateError as e:
                        BlinkLogger().log_error(e)
                    return

            # "Unauthorized" means not in the address book, and nothing else.
            #
            # This used to reject a caller who WAS a contact whenever their
            # presence policy was not 'allow'. A presence policy answers "may
            # they see whether I am available"; it has no business answering
            # "may they ring me". Taking calls from somebody you do not share
            # your availability with is an ordinary thing to want, and it was
            # impossible with this setting on.
            #
            # Somebody you do not want to hear from at all is blocked, which is
            # its own list and its own check above.
            if session.account.audio.reject_unauthorized_contacts:
                if match_contact is None:
                    BlinkLogger().log_info("Rejecting audio call from %s: not in the address book" % caller_name)
                    nc_title = 'Unauthorized Caller Rejected'
                    nc_body = 'Call refused: not in your contacts'
                    NSApp.delegate().gui_notify(nc_title, nc_body, subtitle=caller_name)
                    try:
                        session.reject(603)
                    except IllegalStateError as e:
                        BlinkLogger().log_error(e)
                    return

        # save session subject
        try:
            session.subject = data.headers['Subject'].body
        except KeyError:
            session.subject = None

        # X-Video-Room: sylkrtc -- SylkServer's focus invites us with audio and chat on behalf
        # of someone in its video room; the room has video there, over sylkrtc (WebRTC)
        try:
            video_room = data.headers['X-Video-Room'].body
            video_room = video_room.decode() if isinstance(video_room, bytes) else str(video_room)
            session.blink_video_room = video_room.strip().lower() or None
        except KeyError:
            session.blink_video_room = None

        # at this stage call is allowed and will alert the user
        self.incomingSessions.add(session)

        if self.pause_music:
            MusicApplications().pause()

        settings = SIPSimpleSettings()
        stream_type_list = list(set(stream.type for stream in streams))

        # A neighbour's file is taken without a panel, so it is taken
        # without a ringtone either: a sound that announces a question is
        # noise when there is no question. Decided BEFORE the ringer is
        # told, rather than by stopping it a moment later -- the tone
        # starts inside add_incoming, and a tone started and stopped is
        # still a tone the room hears.
        silent_auto_accept = (session.account is BonjourAccount()
                              and stream_type_list == ['file-transfer'])
        if not silent_auto_accept:
            self.ringer.add_incoming(session, streams)
        session.blink_supported_streams = streams
        # a stereo offer, with stereo enabled: the SDK in stereo while it rings, to answer it in stereo
        StereoCalls().incoming(session, streams)

        if match_contact:
            if settings.chat.auto_accept and stream_type_list == ['chat'] and NSApp.delegate().contactsWindowController.my_device_is_active:
                BlinkLogger().log_info("Automatically accepting chat session from %s" % format_identity_to_string(session.remote_identity))
                self.startIncomingSession(session, streams)
                return
        elif session.account is BonjourAccount() and stream_type_list == ['chat']:
            BlinkLogger().log_info("Automatically accepting Bonjour chat session from %s" % format_identity_to_string(session.remote_identity))
            self.startIncomingSession(session, streams)
            return

        if silent_auto_accept:
            # No panel at all, and no ringtone -- see above. A neighbour
            # is on this network, in this room, and already in the Bonjour
            # list: there is nobody else who could be offering, so the
            # question has one answer and asking it puts a panel in front
            # of the user for every file. The transfer announces itself
            # when it lands -- a bubble in the conversation, and a banner
            # if they are not looking at it.
            BlinkLogger().log_info("Automatically accepting file transfer from "
                                   "Bonjour neighbour %s"
                                   % format_identity_to_string(session.remote_identity))
            self.startIncomingSession(session, streams)
            return

        if stream_type_list == ['file-transfer'] and 'screencapture' in streams[0].file_selector.name:
            if NSApp.delegate().contactsWindowController.my_device_is_active:
                BlinkLogger().log_info("Automatically accepting screenshot from %s" % format_identity_to_string(session.remote_identity))
                self.startIncomingSession(session, streams)
                return

        try:
            session.send_ring_indication()
        except IllegalStateError as e:
            BlinkLogger().log_info("IllegalStateError: %s" % e)
        else:
            if settings.answering_machine.enabled and settings.answering_machine.answer_delay == 0:
                self.startIncomingSession(session, [s for s in streams if s.type=='audio'], answeringMachine=True)
            else:
                self.addControllerWithSession_(session)
                self.alertPanel.addIncomingSession(session)
                self.alertPanel.show()

        if session.account is not BonjourAccount() and not session.account.web_alert.show_alert_page_after_connect:
            self.show_web_alert_page(session)

    def _NH_SIPSessionNewOutgoing(self, session, data):
        self.ringer.add_outgoing(session, data.streams)
        if session.transfer_info is not None:
            # This Session was created as a result of a transfer
            self.addControllerWithSessionTransfer_(session)

    def _NH_AudioStreamGotDTMF(self, sender, data):
        key = data.digit
        filename = 'dtmf_%s_tone.wav' % {'*': 'star', '#': 'pound'}.get(key, key)
        wave_player = WavePlayer(SIPApplication.voice_audio_mixer, Resources.get(filename))
        self.notification_center.add_observer(self, sender=wave_player)
        SIPApplication.voice_audio_bridge.add(wave_player)
        wave_player.start()

    def _NH_WavePlayerDidFail(self, sender, data):
        self.notification_center.remove_observer(self, sender=sender)

    def _NH_WavePlayerDidEnd(self, sender, data):
        self.notification_center.remove_observer(self, sender=sender)

    def _NH_BlinkSessionDidEnd(self, session_controller, data):
        if session_controller.session is not None and session_controller.session.direction == "incoming":
            if session_controller.accounting_for_answering_machine:
                self.log_incoming_session_missed(session_controller, data)
            else:
                self.log_incoming_session_ended(session_controller, data)
        else:
            self.log_outgoing_session_ended(session_controller, data)

    def _NH_BlinkSessionDidFail(self, session_controller, data):
        if data.direction == "outgoing":
            if data.code == 487:
                self.log_outgoing_session_cancelled(session_controller, data)
            else:
                self.log_outgoing_session_failed(session_controller, data)
        elif data.direction == "incoming":
            session = session_controller.session
            if data.code == 487 and data.failure_reason == 'Call completed elsewhere':
                self.log_incoming_session_answered_elsewhere(session_controller, data)
            else:
                self.log_incoming_session_missed(session_controller, data)

            if data.code == 487 and data.failure_reason == 'Call completed elsewhere':
                pass
            elif data.streams == ['file-transfer']:
                pass
            else:
                session_controller.log_info("Missed incoming session from %s" % format_identity_to_string(session.remote_identity))
                if 'audio' in data.streams:
                    NSApp.delegate().noteMissedCall()

                nc_title = 'Missed Call (' + ", ".join(data.streams)  + ')'
                nc_subtitle = 'From %s' % format_identity_to_string(session.remote_identity, check_contact=True, format='full')
                nc_body = 'Missed call at %s' % data.timestamp.strftime("%Y-%m-%d %H:%M")
                NSApp.delegate().gui_notify(nc_title, nc_body, nc_subtitle)


@implementer(IObserver)
class SessionController(NSObject):
    call_origin = None          # what started the call, when it is placed later (StereoCalls.start)

    session = None
    state = STATE_IDLE
    sub_state = None
    routes = None
    target_uri = None
    endingBy = None
    answeringMachineMode = False
    failureReason = None
    inProposal = False
    proposalOriginator = None
    waitingForITunes = False
    waitingForLocalVideo = False
    streamHandlers = None
    chatPrintView = None
    remote_conference_has_audio = False
    transfer_window = None
    outbound_audio_calls = 0
    pending_chat_messages = {}
    info_panel = None
    call_id = None
    from_tag = None
    to_tag = None
    dealloc_timer = None
    answering_machine_filename = ''
    do_not_disturb_until_end = False
    previous_conference_users = None
    notify_when_participants_changed = False
    transport = None
    cancelled_during_dns_lookup = False
    retries = 0
    display_name = None
    # Per call, and set per instance in every init: callers mutate these in
    # place (encryption['audio'][...] = ...), so a dict here would be one
    # dict shared by every SessionController that has not been reset yet.
    encryption = None
    # {stream type: {'name': ..., 'sampleRate': ...}}, filled as each media
    # stream starts.
    codecs = None
    device_id = None
    finished = False
    # Set by ContactWindowController.joinConference() before the streams are
    # started: at that point nothing has been sent yet, so remote_focus (which
    # only arrives with the remote Contact header) cannot be consulted.
    is_conference = False
    remote_focus = False
    
    @property
    def sessionControllersManager(self):
        return NSApp.delegate().contactsWindowController.sessionControllersManager

    def initWithAccount_target_displayName_contact_(self, account, target_uri, display_name, contact):
        global SessionIdentifierSerial
        self = objc.super(SessionController, self).init()
        SessionIdentifierSerial += 1
        BlinkLogger().log_debug("Creating %s" % self)
        self.display_name = sip_prefix_pattern.sub("", display_name)
        self.remoteIdentity = target_uri
        self.contact = contact
        self.account = account
        self.target_uri = target_uri
        self.postdial_string = None
        self.identifier = SessionIdentifierSerial
        self.streamHandlers = []
        self.encryption = {}
        self.codecs = {}
        self.cancelledStream = None
        self.remote_focus = False
        self.conference_info = None
        self.invited_participants = []
        self.nickname = None
        self.subject = None
        self.conference_shared_files = []
        self.pending_removal_participants = set()
        self.failed_to_join_participants = {}
        self.mustCloseAudioDrawer = True
        self.open_chat_window_only = False
        self.try_next_hop = True

        # used for accounting
        if self.contact and type(self.contact) == BonjourBlinkContact:
            self.device_id = self.contact.id
        self.history_id = str(uuid.uuid1())
        self.accounting_for_answering_machine = False
        self.streams_log = []
        self.participants_log = set()
        self.remote_focus_log = False

        settings = SIPSimpleSettings()
        self.video_consumer = settings.video.container

        if self.contact is not None:
            self.log_info('Local contact: %s' % self.contact.name)

        self.notification_center = NotificationCenter()
        self.notification_center.add_observer(self, name='SystemWillSleep')
        self.notification_center.add_observer(self, name='MusicPauseDidExecute')
        self.notification_center.add_observer(self, name='BlinkTransportFailed')
        self.notification_center.add_observer(self, sender=self)

        return self

    def initWithSession_(self, session):
        global SessionIdentifierSerial
        self = objc.super(SessionController, self).init()
        SessionIdentifierSerial += 1
        BlinkLogger().log_debug("Creating %s" % self)
        self.remoteIdentity = session.remote_identity
        self.account = session.account
        self.session = session
        self.postdial_string = None
        self.streamHandlers = []
        self.encryption = {}
        self.codecs = {}
        self.identifier = SessionIdentifierSerial
        self.cancelledStream = None
        self.remote_focus = False
        self.conference_info = None
        self.invited_participants = []
        self.nickname = None
        self.subject = None
        self.conference_shared_files = []
        self.pending_removal_participants = set()
        self.failed_to_join_participants = {}
        self.mustCloseAudioDrawer = True
        self.open_chat_window_only = False
        self.try_next_hop = True
        self.call_id = session._invitation.call_id
        self.display_name = session.remote_identity.display_name
            
        if session.account is not BonjourAccount():
            self.target_uri = SIPURI.new(session.remote_identity.uri)
            self.contact = NSApp.delegate().contactsWindowController.getFirstContactFromAllContactsGroupMatchingURI(self.remoteAOR)
            if self.contact:
                self.display_name = self.contact.name
        else:
            self.target_uri = session._invitation.remote_contact_header.uri
            self.contact = NSApp.delegate().contactsWindowController.model.getBonjourContactMatchingUri(str(self.target_uri))
            if self.contact:
                self.display_name = self.contact.name

        # used for accounting
        if self.contact and type(self.contact) == BonjourBlinkContact:
            self.device_id = self.contact.id
        self.history_id = str(uuid.uuid1())
        self.accounting_for_answering_machine = False
        self.streams_log = [stream.type for stream in session.proposed_streams or []]
        self.participants_log = set()
        self.remote_focus_log = False

        settings = SIPSimpleSettings()
        self.video_consumer = settings.video.container

        self.log_info('Invite from: "%s" <%s> with %s' % (session.remote_identity.display_name, session.remote_identity.uri, ", ".join(self.streams_log)))
        self.log_info('Local contact: %s' % self.contact)

        self.notification_center = NotificationCenter()
        self.notification_center.add_observer(self, name='SystemWillSleep')
        self.notification_center.add_observer(self, name='MusicPauseDidExecute')
        self.notification_center.add_observer(self, name='BlinkTransportFailed')
        self.notification_center.add_observer(self, sender=self)
        self.notification_center.add_observer(self, sender=self.session)

        self.initInfoPanel()

        return self

    def initWithSessionTransfer_(self, session):
        global SessionIdentifierSerial
        self = objc.super(SessionController, self).init()
        SessionIdentifierSerial += 1
        BlinkLogger().log_debug("Creating %s" % self)
        self.remoteIdentity = session.remote_identity
        self.target_uri = SIPURI.new(session.remote_identity.uri)
        self.account = session.account
        self.session = session
        self.postdial_string = None
        self.streamHandlers = []
        self.encryption = {}
        self.codecs = {}
        self.identifier = SessionIdentifierSerial
        self.cancelledStream = None
        self.remote_focus = False
        self.conference_info = None
        self.invited_participants = []
        self.nickname = None
        self.subject = None
        self.conference_shared_files = []
        self.pending_removal_participants = set()
        self.failed_to_join_participants = {}
        self.mustCloseAudioDrawer = True
        self.open_chat_window_only = False
        self.try_next_hop = True

        self.initInfoPanel()

        if session.account is not BonjourAccount():
            self.contact = NSApp.delegate().contactsWindowController.getFirstContactFromAllContactsGroupMatchingURI(self.remoteAOR)
        else:
            self.contact = NSApp.delegate().contactsWindowController.model.getBonjourContactMatchingUri(str(self.target_uri))

        # used for accounting
        if self.contact and type(self.contact) == BonjourBlinkContact:
            self.device_id = self.contact.id
        self.history_id = str(uuid.uuid1())
        self.accounting_for_answering_machine = False
        self.streams_log = [stream.type for stream in session.proposed_streams or []]
        self.participants_log = set()
        self.remote_focus_log = False

        settings = SIPSimpleSettings()
        self.video_consumer = settings.video.container

        self.log_info('Invite to: "%s" <%s> with %s' % (session.remote_identity.display_name, session.remote_identity.uri, ", ".join(self.streams_log)))

        self.notification_center = NotificationCenter()
        self.notification_center.add_observer(self, name='SystemWillSleep')
        self.notification_center.add_observer(self, name='MusicPauseDidExecute')
        self.notification_center.add_observer(self, name='BlinkTransportFailed')
        self.notification_center.add_observer(self, sender=self)
        self.notification_center.add_observer(self, sender=self.session)

        for stream in session.proposed_streams:
            if self.allowsStreamOfType(stream.type) and not self.hasStreamOfType(stream.type):
                handlerClass = StreamHandlerForType[stream.type]
                stream_controller = handlerClass(self, stream)
                self.streamHandlers.append(stream_controller)
                stream_controller.startOutgoing(False)

        return self

    @property
    def remoteAOR(self):
        return format_identity_to_string(self.target_uri)

    @objc.python_method
    def startDeallocTimer(self):
        self.notification_center.remove_observer(self, sender=self)
        self.notification_center.remove_observer(self, name='SystemWillSleep')
        self.notification_center.remove_observer(self, name='MusicPauseDidExecute')
        self.notification_center.remove_observer(self, name='BlinkTransportFailed')

        self.destroyInfoPanel()
        self.contact = None

        if self.dealloc_timer is None:
            self.dealloc_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(7.0, self, "deallocTimer:", None, True)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.dealloc_timer, NSRunLoopCommonModes)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.dealloc_timer, NSEventTrackingRunLoopMode)

    @objc.python_method
    def updateDisplayName(self, display_name):
        self.display_name = sip_prefix_pattern.sub("", display_name)
        if display_name is not None:
            self.notification_center.post_notification("BlinkSessionChangedDisplayName", sender=self)

    def deallocTimer_(self, timer):
        self.resetSession(dealloc=True)

    def dealloc(self):
        self.notification_center = None
        objc.super(SessionController, self).dealloc()

    @objc.python_method
    def bonjour_instance_id(self):
        """The bare instance id of the Bonjour neighbour this session is with, or None.

        What anything kept from the call is filed under: the transport address
        the neighbour answers on changes every time it starts.
        """
        if not isinstance(self.account, BonjourAccount):
            return None
        from SMSWindowManager import bare_instance_id
        instance_id = bare_instance_id(getattr(self, 'device_id', None))
        if not instance_id:
            try:
                contact = NSApp.delegate().contactsWindowController.getBonjourContact(None, str(self.target_uri))
            except Exception:
                contact = None
            instance_id = bare_instance_id(getattr(contact, 'id', None))
        return instance_id or None

    @objc.python_method
    def log_info(self, text):
        BlinkLogger().log_info("[Session %d with %s] %s" % (self.identifier, self.remoteAOR, text))

    @objc.python_method
    def log_debug(self, text):
        BlinkLogger().log_debug("[Session %d with %s] %s" % (self.identifier, self.remoteAOR, text))

    @objc.python_method
    def log_error(self, text):
        BlinkLogger().log_error("[Session %d with %s] %s" % (self.identifier, self.remoteAOR, text))

    @objc.python_method
    def allowsStreamOfType(self, stype):
        """Whether this session may carry a stream of the given type.

        The manager's check, except that a conference's chat is exempt from
        chat.enable_msrp_chat (which isMediaTypeSupported('chat') reflects):
        without that exemption switching the preference off would break Join
        Conference, which rides the same MSRP plane.
        """
        if stype == 'chat' and (self.is_conference or self.remote_focus or (self.session is not None and self.session.remote_focus)):
            return True

        return self.sessionControllersManager.isMediaTypeSupported(stype)

    @objc.python_method
    def isActive(self):
        return self.state in (STATE_CONNECTED, STATE_CONNECTING, STATE_DNS_LOOKUP)

    @objc.python_method
    def canProposeMediaStreamChanges(self):
        return not self.inProposal and self.state == STATE_CONNECTED and self.sub_state in ("normal", None)

    @objc.python_method
    def canStartSession(self):
        return self.state in (STATE_IDLE, STATE_FINISHED, STATE_FAILED)

    @objc.python_method
    def canCancelProposal(self):
        if self.session is None:
            return False

        if self.session.state in ('cancelling_proposal', 'received_proposal', 'accepting_proposal', 'rejecting_proposal', 'accepting', 'incoming'):
            return False

        return True

    @objc.python_method
    def acceptIncomingProposal(self, streams):
        self.handleIncomingStreams(streams, True)
        if self.session is not None:
            self.session.accept_proposal(streams)

    @objc.python_method
    def handleIncomingStreams(self, streams, is_update=False, add_to_conference=False):
        try:
            # give priority to chat stream so that we do not open audio drawer for composite streams
            sorted_streams = sorted(streams, key=lambda stream: 0 if stream.type in ('chat', 'video') else 1)
            has_video = any(s for s in streams if s.type=='video')
            handled_types = set()
            for stream in sorted_streams:
                if self.allowsStreamOfType(stream.type):
                    if stream.type in handled_types:
                        self.log_info("Stream type %s has already been handled" % stream.type)
                        continue

                    controller = self.streamHandlerOfType(stream.type)
                    if controller is None:
                        handled_types.add(stream.type)
                        handler = StreamHandlerForType.get(stream.type, None)
                        controller = handler(self, stream)
                        self.streamHandlers.append(controller)
                        if stream.type not in self.streams_log:
                            self.streams_log.append(stream.type)
                    else:
                        controller.stream = stream

                    if stream.type == "chat":
                        # don't keep video on top
                        video_stream = self.streamHandlerOfType("video")
                        if video_stream and video_stream.videoWindowController and video_stream.videoWindowController.always_on_top:
                            video_stream.videoWindowController.toogleAlwaysOnTop()

                    if stream.type == "audio":
                        controller.startIncoming(is_update=is_update, is_answering_machine=self.answeringMachineMode, add_to_conference=add_to_conference)
                    else:
                        controller.startIncoming(is_update=is_update)
                else:
                    self.log_info("Unknown incoming Stream type: %s (%s)" % (stream, stream.type))
                    raise TypeError("Unsupported stream type %s" % stream.type)

            if not is_update:
                contact_parameters = None
                if self.session.remote_focus and self.session.account is not BonjourAccount():
                    # a focus calling us (a REFER-initiated invitation into a room): the same device id as on
                    # connect() (RFC 5626 +sip.instance), so the focus publishes it as this endpoint's
                    # participant_id and the video room's gateway, told the same on join, knows the leg is us
                    instance_id = SIPSimpleSettings().instance_id
                    if instance_id:
                        contact_parameters = {'+sip.instance': '"<%s>"' % instance_id}
                self.session.accept(streams, contact_parameters=contact_parameters)
        except Exception as exc:
            # if there was some exception, reject the session
            if is_update:
                self.log_info("Error initializing additional streams: %s" % exc)
            else:
                self.log_info("Error initializing incoming session, rejecting it: %s" % exc)
                try:
                    self.session.reject(500)
                except (IllegalDirectionError, IllegalStateError) as e:
                    BlinkLogger().log_error(e)
                log_data = NotificationData(direction='incoming', target_uri=format_identity_to_string(self.target_uri, check_contact=True), timestamp=datetime.now(), code=500, originator='local', reason='Session already terminated', failure_reason=exc, streams=self.streams_log, focus=self.remote_focus_log, participants=self.participants_log, call_id=self.call_id, from_tag='', to_tag='')
                self.notification_center.post_notification("BlinkSessionDidFail", sender=self, data=log_data)

    @objc.python_method
    def setAnsweringMachineMode_(self, flag):
        self.answeringMachineMode = flag

    @objc.python_method
    def hasStreamOfType(self, stype):
        return any(s for s in self.streamHandlers if s.stream and s.stream.type==stype)

    @objc.python_method
    def streamHandlerOfType(self, stype):
        try:
            return next((s for s in self.streamHandlers if s.stream and s.stream.type==stype))
        except StopIteration:
            return None

    @objc.python_method
    def streamHandlerForStream(self, stream):
        try:
            return next((s for s in self.streamHandlers if s.stream==stream))
        except StopIteration:
            return None

    @objc.python_method
    def setVideoConsumer(self, type=None):
        self.log_debug('setVideoConsumer to %s' % type)
        self.video_consumer = type

        audio_stream = self.streamHandlerOfType("audio")
        video_stream = self.streamHandlerOfType("video")
        chat_stream = self.streamHandlerOfType("chat")
        chatWindowController = NSApp.delegate().chatWindowController
        contactsWindowController = NSApp.delegate().contactsWindowController

        if self.video_consumer == "standalone":
            if chat_stream and chatWindowController.selectedSessionController() == self:
                chatWindowController.setVideoProducer(None)
            if audio_stream and contactsWindowController.getSelectedAudioSession() == self:
                contactsWindowController.setVideoProducer(None)
            if video_stream:
                video_stream.showVideoWindow()

        elif self.video_consumer == "chat":
            if audio_stream and contactsWindowController.getSelectedAudioSession() == self:
                contactsWindowController.setVideoProducer(None)
            if video_stream:
                chatWindowController.drawer.open()
                video_stream.hideVideoWindow()
                if video_stream.status == STREAM_CONNECTED:
                    chatWindowController.setVideoProducer(video_stream.stream.producer)
                else:
                    chatWindowController.setVideoProducer(SIPApplication.video_device.producer)
        elif self.video_consumer == "audio":
            if chat_stream and chatWindowController.selectedSessionController() == self:
                chatWindowController.setVideoProducer(None)

            if video_stream:
                video_stream.hideVideoWindow()
                if video_stream.status == STREAM_CONNECTED:
                    contactsWindowController.setVideoProducer(video_stream.stream.producer)
                else:
                    contactsWindowController.setVideoProducer(SIPApplication.video_device.producer)

        elif self.video_consumer is None:
            if chat_stream and chatWindowController.selectedSessionController() == self:
                chatWindowController.setVideoProducer(None)
        
            if audio_stream and contactsWindowController.getSelectedAudioSession() == self:
                contactsWindowController.setVideoProducer(None)

            if video_stream:
                video_stream.hideVideoWindow()

    @objc.python_method
    def end(self):
        if self.finished:
            return

        self.finished = True
        self.log_info("End in state %s" % self.state)

        if self.state in (STATE_DNS_LOOKUP, STATE_IDLE):
            self.cancelled_during_dns_lookup = True
            log_data = NotificationData(timestamp=datetime.now(), target_uri=format_identity_to_string(self.target_uri, check_contact=True), streams=self.streams_log, focus=self.remote_focus_log, participants=self.participants_log, call_id=self.call_id, from_tag='', to_tag='')
            self.notification_center.post_notification("BlinkSessionDidEnd", sender=self, data=log_data)

        if self.session is not None and self.session.state is not None:
            self.session.end()
        else:
            # Not started in the middleware: hung up before the INVITE went
            # out (during the DNS lookup or the wait for the camera). Nothing
            # else ends the streams then, and they hold the devices: an
            # AudioStream puts its bridge on the voice mixer as soon as it is
            # created (the microphone stays open) and the video window's
            # preview keeps the camera running, both until Blink quits.
            for streamHandler in list(self.streamHandlers):
                stream = streamHandler.stream
                if stream is not None:
                    for action in ('deactivate', 'end'):
                        try:
                            getattr(stream, action)()
                        except Exception as e:
                            self.log_info("Cannot %s the %s stream of a session that did not start: %s" % (action, stream.type, e))
                if stream is not None:
                    # Whichever controller hung up is already ending and
                    # ignores this (end() is re-entrant: endStream() comes
                    # back here and returns at self.finished); the others,
                    # the video window and its preview above all, are not.
                    try:
                        streamHandler.end()
                    except Exception as e:
                        self.log_info("Cannot end the %s controller of a session that did not start: %s" % (stream.type, e))

    @objc.python_method
    def endStream(self, streamHandler):
        if self.session is not None:
            if streamHandler.stream.type == "audio" and self.hasStreamOfType("video") and len(self.streamHandlers) == 2:
                self.log_debug("ending session with audio and video streams")
                # if session is video end it
                self.end()
                return True
            elif streamHandler.stream.type == "chat" and self.hasStreamOfType("audio"):
                self.log_debug("ending session with audio and chat streams")
                self.end()
                return True
            elif self.streamHandlers == [streamHandler]:
                # session established, streamHandler is the only stream
                self.log_debug("Ending session with %s stream" % streamHandler.stream.type)
                # end the whole session
                self.end()
                return True
            elif len(self.streamHandlers) > 1 and self.session.streams:
                self.log_debug("we have several streams ongoing")
                # session established, streamHandler is one of many streams
                if self.canProposeMediaStreamChanges():
                    streams_to_remove = [streamHandler.stream]
                    if streamHandler.stream.type == "audio":
                        for _streamHandler in self.streamHandlers:
                            if _streamHandler.stream.type == "video":
                                streams_to_remove.append(_streamHandler.stream)
                
                    self.log_info("Removing %s streams" % ", ".join(s.type for s in streams_to_remove))
                    try:
                        self.session.remove_streams(streams_to_remove)
                        self.notification_center.post_notification("BlinkSentRemoveProposal", sender=self)
                    except IllegalStateError as e:
                        self.log_info("IllegalStateError: %s" % e)
                        if streamHandler.stream.type == "audio":
                            # end the whole session otherwise we keep hearing each other after audio tile is gone
                            self.log_info("Ending session with %s stream" % streamHandler.stream.type)
                            self.end()
                        else:
                            streamHandler.changeStatus(STREAM_FAILED, 'Illegal State Error')

                    return True
                else:
                    self.log_info("Another proposal is already in progress")
                    self.end()
                    return False

            elif not self.streamHandlers and streamHandler.stream is None: # 3
                # session established, streamHandler is being proposed but not yet established
                self.log_info("Ending session with not-established %s stream" % streamHandler.stream.type)
                self.end()
                return True
            else:
                self.log_info("we have unclear streams")
                # session not yet established
                if self.session.streams is None:
                    self.end()
                    return True
                return False

    @objc.python_method
    def cancelProposal(self, streamController):
        self.log_debug("cancelProposal %s" % streamController)
        stream = streamController.stream
        if self.session is not None:
            if self.canCancelProposal():
                self.log_info("Cancelling proposal for %s stream" % stream.type)
                self.cancelledStream = stream
                try:
                    self.session.cancel_proposal()
                    streamController.changeStatus(STREAM_CANCELLING)
                    self.notification_center.post_notification("BlinkWillCancelProposal", sender=self.session)
                    self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)

                except IllegalStateError as e:
                    self.log_info("IllegalStateError: %s" % e)
                    self.session.end()
            else:
                self.log_info("Cancelling proposal is already in progress")

    @property
    def ended(self):
        return self.state in (STATE_FINISHED, STATE_FAILED, STATE_DNS_FAILED)

    @objc.python_method
    def removeStreamHandler(self, streamHandler):
        try:
            self.streamHandlers.remove(streamHandler)
        except ValueError:
            return

        # notify Chat Window controller to update the toolbar buttons
        self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)

    @objc.python_method
    @run_in_gui_thread
    def changeSessionState(self, newstate, fail_reason=None):
        self.log_debug("changed state to %s" % newstate)
        self.state = newstate
        # Below it makes a copy of the list because sessionChangedState can have the side effect of removing the handler from the list.
        # This is very bad behavior and should be fixed. -Dan
        for handler in self.streamHandlers[:]:
            handler.sessionStateChanged(newstate, fail_reason)
        self.notification_center.post_notification("BlinkSessionChangedState", sender=self, data=NotificationData(state=newstate, reason=fail_reason))

    @objc.python_method
    def resetSession(self, dealloc=False):
        self.log_info("Reset session")
        # Remove the GUI session if call failed before it started in the middleware (e.g. DNS failure)
        if self.hasStreamOfType("audio"):
            audioStream = self.streamHandlerOfType("audio")
            if audioStream:
                audioStream.removeFromSession()
                NSApp.delegate().contactsWindowController.finalizeAudioSession(audioStream)

        if dealloc and self.dealloc_timer is not None and self.dealloc_timer.isValid():
            self.dealloc_timer.invalidate()
            self.dealloc_timer = None

        self.state = STATE_IDLE
        self.sub_state = None
        self.session = None
        self.endingBy = None
        self.failureReason = None
        self.cancelledStream = None
        cancelled_during_dns_lookup = False
        self.remote_focus = False
        self.remote_focus_log = False
        self.conference_info = None
        self.nickname = None
        self.subject = None
        self.conference_shared_files = []
        self.pending_removal_participants = set()
        self.failed_to_join_participants = {}
        self.participants_log = set()
        self.streams_log = []
        self.remote_conference_has_audio = False
        self.open_chat_window_only = False
        self.call_id = None
        self.from_tag = None
        self.to_tag = None
        self.previous_conference_users = None
        self.notify_when_participants_changed = False
        self.waitingForLocalVideo = False
        self.encryption = {}
        self.codecs = {}

        self.contact = NSApp.delegate().contactsWindowController.getFirstContactFromAllContactsGroupMatchingURI(self.remoteAOR)
        for item in self.invited_participants:
            item.destroy()
        self.invited_participants = []

        SessionControllersManager().removeController(self)

    @objc.python_method
    def initInfoPanel(self):
        if self.info_panel is None:
            try:
                self.info_panel = SessionInfoController(self)
                self.info_panel_was_visible = False
                self.info_panel_last_frame = False
            except Exception:
                traceback.print_exc()

    @objc.python_method
    def destroyInfoPanel(self):
        if self.info_panel is not None:
            self.info_panel.close()
            self.info_panel = None

    @objc.python_method
    def lookup_destination(self, uri):
        self.changeSessionState(STATE_DNS_LOOKUP)
        self.log_info("Lookup destination for %s" % uri)

        is_ip_address = re.match("^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", uri.host.decode()) or ":" in uri.host.decode()

        if self.account is BonjourAccount() and is_ip_address:
            tls_name = self.account.conference.tls_name if "isfocus" in str(uri) else self.account.sip.tls_name
            transport = uri.transport.decode() if isinstance(uri.transport, bytes) else uri.transport
            transport = 'tls' if uri.secure else transport.lower()
            port = uri.port or (5061 if transport=='tls' else 5060)
            if "isfocus" in str(uri) and self.account.conference.tls_name:
                tls_name = self.account.conference.tls_name or uri.host
            else:
                tls_name=self.account.sip.tls_name or uri.host
                
            routes = [Route(address=uri.host, port=port, transport=transport, tls_name=tls_name)]
            self.setRoutesResolved(routes)
            return

        self.lookup_dns(uri)

    @objc.python_method
    @run_in_green_thread
    def lookup_dns(self, target_uri):
        settings = SIPSimpleSettings()
        lookup = DNSLookup()
        self.notification_center.add_observer(self, sender=lookup)

        tls_name = target_uri.host.decode()
        if self.account is not BonjourAccount():
            if self.account.id.domain == target_uri.host.decode():
                tls_name = self.account.sip.tls_name or self.account.id.domain
            elif "isfocus" in str(target_uri) and target_uri.host.decode().endswith(self.account.id.domain):
                tls_name = self.account.conference.tls_name or self.account.sip.tls_name or self.account.id.domain

            if self.account.sip.outbound_proxy is not None:
                proxy = self.account.sip.outbound_proxy
                uri = SIPURI(host=proxy.host, port=proxy.port, parameters={'transport': proxy.transport})
                tls_name = self.account.sip.tls_name or proxy.host
                self.log_info("Starting DNS lookup for %s via proxy %s" % (target_uri.host.decode(), uri))
            elif self.account.sip.always_use_my_proxy:
                uri = SIPURI(host=self.account.id.domain)
                tls_name = self.account.sip.tls_name or self.account.id.domain
                self.log_info("Starting DNS lookup for %s via proxy of account %s" % (target_uri.host.decode(), self.account.id))
            else:
                uri = target_uri
                self.log_info("Starting DNS lookup for %s" % target_uri.host.decode())

        else:
            if "isfocus" in str(target_uri) and self.account.conference.tls_name:
                tls_name = self.account.conference.tls_name

            uri = target_uri
            self.log_info("Starting DNS lookup for %s" % target_uri.host.decode())

        lookup.lookup_sip_proxy(uri, settings.sip.transport_list, tls_name=tls_name)

    @objc.python_method
    def startCompositeSessionWithStreamsOfTypes(self, stype_tuple):
        # A new call with video and a camera that cannot be opened: it goes on with
        # audio, it must not fail the whole call
        if (self.session is None or self.state in (STATE_FINISHED, STATE_DNS_FAILED, STATE_FAILED)) \
                and any((s[0] if type(s) == tuple else s) == 'video' for s in stype_tuple):
            problem = local_camera_problem()
            if problem is not None:
                self.log_info("Cannot use the camera (%s): calling %s with audio only" % (problem, self.target_uri))
                stype_tuple = [s for s in stype_tuple if (s[0] if type(s) == tuple else s) != 'video']
                if not any((s[0] if type(s) == tuple else s) == 'audio' for s in stype_tuple):
                    stype_tuple.insert(0, 'audio')

        # A new call with the lid closed on the built-in microphone: ask for
        # a microphone first, and do not place the call without one. Only
        # for calls the user starts -- retries and redirects of a call that
        # already passed this are left alone (_restarting_call). Not
        # try_next_hop: that one is True on every fresh controller.
        stypes = [s[0] if type(s) == tuple else s for s in stype_tuple]
        if 'audio' in stypes and not self.hasStreamOfType('audio') and not getattr(self, '_restarting_call', False) and NSThread.isMainThread():
            if not NSApp.delegate().contactsWindowController.ensureMicrophoneForCall():
                self.log_info("Call cancelled, no working microphone")
                if self.session is None and not self.streamHandlers:
                    SessionControllersManager().removeController(self)
                return False

        # What started the call: a redial nobody asked for can be told from the log
        origin, self.call_origin = self.call_origin, None
        if (self.session is None or self.state in (STATE_FINISHED, STATE_DNS_FAILED, STATE_FAILED)) and not self.open_chat_window_only:
            self.log_info("Outgoing call to %s (%s) started by %s" % (self.target_uri, ', '.join(stypes), origin or call_origin()))

        self.finished = False
    
        if self.state in (STATE_FINISHED, STATE_DNS_FAILED, STATE_FAILED):
            self.resetSession()

        self.initInfoPanel()
        self.log_debug("Existing streams: %s" % self.streamHandlers)

        new_session = False
        add_streams = []
        if self.session is None:
            self.session = Session(self.account)
            #self.log_info('Created %s' % self.session)
            if not self.try_next_hop:
                self.routes = None
            self.failureReason = None
            new_session = True

        for stype in stype_tuple:
            if type(stype) == tuple:
                stype, kwargs = stype
                kwargs = dict(kwargs)
            else:
                kwargs = {}
            stereo = bool(kwargs.pop('stereo', False))     # for the stream (a stereo call, StereoCalls.py), not its controller

            if stype not in self.streams_log:
                self.streams_log.append(stype)

            if not self.hasStreamOfType(stype):
                self.log_debug("%s controller does not yet exist" % stype)
                if stype == "file-transfer":
                    NSApp.delegate().contactsWindowController.initFileTransfersWindow()

                stream = None

                if self.allowsStreamOfType(stype):
                    try:
                        handlerClass = StreamHandlerForType[stype]
                    except KeyError:
                        self.log_info("Cannot find media handler for stream of type %s" % stype)
                        return False

                    if stype == 'audio' and stereo:      # a stereo call (StereoCalls.py)
                        stream = handlerClass.createStream(stereo=True)
                    else:
                        stream = handlerClass.createStream()
                    #self.log_info('Created stream %s' % stream)

                if not stream:
                    self.log_info("Cancelled session")
                    return False

                streamController = handlerClass(self, stream)
                self.streamHandlers.append(streamController)
                if stype == 'chat':
                    if (len(stype_tuple) == 1 and self.open_chat_window_only) or (not new_session and not self.canProposeMediaStreamChanges()):
                        # just show the window and wait for user to type before starting the outgoing session
                        streamController.openChatWindow()
                    else:
                        # starts outgoing chat session
                        streamController.startOutgoing(not new_session, **kwargs)
                else:
                    streamController.startOutgoing(not new_session, **kwargs)

                if not new_session:
                    # there is already a session, add audio stream to it
                    add_streams.append(streamController.stream)

                if stype == 'audio':
                    #un-mute mic
                    SIPManager().mute(False)

                if stype == 'video' and self.video_consumer != 'audio':
                    NSApp.delegate().contactsWindowController.drawer.close()

            else:
                streamController = self.streamHandlerOfType(stype)
                self.log_debug("%s controller already exists in %s in status %s" % (stype, self.streamHandlers, streamController.status))
                streamController.resetStream()

                if streamController.status == STREAM_IDLE and len(stype_tuple) == 1:
                    # starts outgoing chat session
                    if self.streamHandlers == [streamController]:
                        new_session = True
                    else:
                        add_streams.append(streamController.stream)
                    streamController.startOutgoing(not new_session, **kwargs)
                else:
                    add_streams.append(streamController.stream)
                    streamController.startOutgoing(not new_session, **kwargs)

        for streamController in self.streamHandlers:
            if streamController.type not in self.streams_log: # old handler, not dealt with above
                self.log_debug("%s controller already exists" % streamController.type)
                streamController.resetStream()
                streamController.startOutgoing(not new_session, **kwargs)

        if new_session or self.state == STATE_IDLE:
            if not self.open_chat_window_only:
                # starts outgoing session
                if self.routes and self.try_next_hop:
                    self.connectSession()

                    if self.info_panel_was_visible:
                        self.info_panel.show()
                        self.info_panel.window.setFrame_display_animate_(self.info_panel_last_frame, True, True)
                else:
                    if SIPSimpleSettings().audio.pause_music:
                        if any(streamHandler.stream.type=='audio' for streamHandler in self.streamHandlers):
                            self.waitingForITunes = True
                            MusicApplications().pause()
                            # start a timer in case something goes wrong with the music interface if stop notification never arives
                            music_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(0.5, self, "musicTimer:", None, False)
                            NSRunLoop.currentRunLoop().addTimer_forMode_(music_timer, NSRunLoopCommonModes)
                            NSRunLoop.currentRunLoop().addTimer_forMode_(music_timer, NSEventTrackingRunLoopMode)
                        else:
                            self.waitingForITunes = False

                    outdev = SIPSimpleSettings().audio.output_device
                    indev = SIPSimpleSettings().audio.input_device
                    if outdev == "system_default":
                        outdev = "System Default"
                    if indev == "system_default":
                        indev = "System Default"

                    if any(streamHandler.stream.type=='audio' for streamHandler in self.streamHandlers):
                        self.log_info("Selected audio input/output devices: %s/%s" % (indev, outdev))
                        global OUTBOUND_AUDIO_CALLS
                        OUTBOUND_AUDIO_CALLS += 1
                        self.outbound_audio_calls = OUTBOUND_AUDIO_CALLS

                    if host is None or host.default_ip is None:
                        self.setRoutesFailed("No Internet connection")

                    else:
                        # used to start DNS lookup here, but not we are waiting for local camera
                        if any(streamHandler.stream.type=='video' for streamHandler in self.streamHandlers):
                            self.waitingForLocalVideo = True
                        else:
                            self.cancelled_during_dns_lookup = False
                            self.lookup_destination(self.target_uri)

        else:
            if self.canProposeMediaStreamChanges():
                self.inProposal = True
                self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)
                self.log_info("Proposing %s stream%s" % (", ".join(stream.type for stream in add_streams), 's' if len(add_streams) > 1 else ''))
                try:
                   self.session.add_streams(add_streams)
                   self.notification_center.post_notification("BlinkSentAddProposal", sender=self)
                except IllegalStateError as e:
                    self.inProposal = False
                    self.log_info("IllegalStateError: %s" % e)
                    log_data = NotificationData(timestamp=datetime.now(), failure_reason=e, proposed_streams=add_streams)
                    self.notification_center.post_notification("BlinkProposalDidFail", sender=self, data=log_data)
                    self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)
                    return False
            else:
                self.log_info("A stream proposal is already in progress")
                log_data = NotificationData(timestamp=datetime.now(), failure_reason='Proposal in progress', proposed_streams=add_streams)
                self.notification_center.post_notification("BlinkProposalDidFail", sender=self, data=log_data)
                return False

        self.open_chat_window_only = False
        return True

    @objc.python_method
    def startSessionWithStreamOfType(self, stype, kwargs={}): # pyobjc doesn't like **kwargs
        return self.startCompositeSessionWithStreamsOfTypes(((stype, kwargs), ))

    @objc.python_method
    def startAudioSession(self):
        return self.startSessionWithStreamOfType("audio")

    @objc.python_method
    def startChatSession(self):
        return self.startSessionWithStreamOfType("chat")

    @objc.python_method
    def startVideoSession(self):
        return self.startCompositeSessionWithStreamsOfTypes(("audio", "video"))

    @objc.python_method
    def offerFileTransfer(self, file_path, content_type=None):
        return self.startSessionWithStreamOfType("chat", {"file_path":file_path, "content_type":content_type})

    @objc.python_method
    def addAudioToSession(self):
        if not self.hasStreamOfType("audio"):
            self.startSessionWithStreamOfType("audio")

    @objc.python_method
    def removeAudioFromSession(self):
        if self.hasStreamOfType("audio"):
            audioStream = self.streamHandlerOfType("audio")
            self.endStream(audioStream)

    @objc.python_method
    def addChatToSession(self):
        self.startSessionWithStreamOfType("chat")

    @objc.python_method
    def removeChatFromSession(self):
        if self.hasStreamOfType("chat"):
            chatStream = self.streamHandlerOfType("chat")
            self.endStream(chatStream)

    @objc.python_method
    def conferenceVideoRoom(self):
        """(video room address, RoomTarget or None) when this session is to a conference room that can have video
        over WebRTC (SylkServer; a room of another SylkServer included), else None (ChatController.conferenceVideo)."""
        if self.account is None or self.account is BonjourAccount() or self.target_uri is None:
            return None
        from WebRTCSupport import room_video, split_uri
        user, host = split_uri(self.target_uri)
        if not (self.remote_focus or self.is_conference or (host or '').startswith(('conference.', 'videoconference.'))):
            return None
        return room_video(self.target_uri, self.account)

    @objc.python_method
    def addVideoToSession(self):
        # a conference room with video over WebRTC: there (its audio too, the chat staying here), never SIP video --
        # from wherever Add Video is asked (the audio tile's menu, the Call menu, the chat window's toolbar)
        if not self.hasStreamOfType("video"):
            try:
                from WebRTCSupport import active_videoroom, join_video_conference, show_videoroom_window
                room = active_videoroom(self.target_uri)
                if room is not None:
                    show_videoroom_window(room)
                    return
                video = self.conferenceVideoRoom()
                if video is not None:
                    room = join_video_conference(self.account, video[0], audio=True, video=True, target=video[1])
                    if room is not None:
                        self.log_info("Add Video: the conference goes to its video room %s over WebRTC" % room.room)
                        return
                    self.log_info("Add Video: cannot join the video room %s, adding SIP video" % video[0])
            except Exception:
                from util import log_gui_exception
                log_gui_exception('adding video to the conference %s' % self.remoteAOR)
                return
        if not self.hasStreamOfType("video"):
            if not self.hasStreamOfType("audio"):
                self.startCompositeSessionWithStreamsOfTypes(("audio", "video"))
            else:
                self.startSessionWithStreamOfType("video")

    @objc.python_method
    def removeVideoFromSession(self):
        if self.hasStreamOfType("video"):
            videoStream = self.streamHandlerOfType("video")
            self.endStream(videoStream)

    @property
    def titleLong(self):
        if self.display_name and self.display_name != 'None' and not self.display_name.startswith('sip:') and not self.display_name.startswith('sips:'):
            aor = format_identity_to_string(self.remoteIdentity, format='aor')
            if self.display_name != aor and not self.display_name.startswith(aor):
                return "%s <%s>" % (self.display_name.title(), aor)
            else:
                return aor
        else:
            return format_identity_to_string(self.remoteIdentity, format='full', check_contact=True)

    @property
    def titleShort(self):
        aor = format_identity_to_string(self.remoteIdentity, format='aor')
        if self.display_name and self.display_name not in ('None', aor) and not self.display_name.startswith('sip:') and not self.display_name.startswith('sips:'):
            ret = self.display_name
        else:
            ret = format_identity_to_string(self.remoteIdentity, format='compact', check_contact=True)
        return ret

    @property
    def displayTitleLong(self):
        """titleLong, for the screen only.

        titleLong itself is also what the log lines are built from, and a
        log that names an invented person is a log nobody can follow, so
        the mangling lives on a second property and every window title,
        tab label and menu item is moved onto it instead.
        """
        from ContactMangler import mangled_text
        return mangled_text(self.titleLong,
                            uri=str(getattr(self, 'remoteAOR', '') or ''))

    @property
    def displayTitleShort(self):
        """titleShort, for the screen only. See displayTitleLong."""
        from ContactMangler import mangled_text
        return mangled_text(self.titleShort,
                            uri=str(getattr(self, 'remoteAOR', '') or ''))

    @objc.python_method
    @run_in_gui_thread
    def setRoutesFailed(self, msg):
        self.startDeallocTimer()
        self.log_info("Routing failure: '%s'" % msg)
        log_data = NotificationData(direction='outgoing', target_uri=format_identity_to_string(self.target_uri, check_contact=True), timestamp=datetime.now(), code=478, originator='local', reason='DNS Lookup Failed', failure_reason='DNS Lookup Failed', streams=self.streams_log, focus=self.remote_focus_log, participants=self.participants_log, call_id='', from_tag='', to_tag='')
        self.notification_center.post_notification("BlinkSessionDidFail", sender=self, data=log_data)
        self.changeSessionState(STATE_FAILED, NSLocalizedString(msg, "Label"))
                        
    @objc.python_method
    @run_in_gui_thread
    def cancelBeforeDNSLookup(self):
        self.log_info("Session cancelled before DNS lookup")
        self.notification_center.post_notification("BlinkSessionCancelledBeforeDNSLookup", sender=self)

    @objc.python_method
    def _NH_BlinkSessionCancelledBeforeDNSLookup(self, sender, data):
        log_data = NotificationData(direction='outgoing', target_uri=format_identity_to_string(self.target_uri, check_contact=True), timestamp=datetime.now(), code=487, originator='local', reason='Session Cancelled', failure_reason='Session Cancelled', streams=self.streams_log, focus=self.remote_focus_log, participants=self.participants_log, call_id='', from_tag='', to_tag='')
        self.notification_center.post_notification("BlinkSessionDidFail", sender=self, data=log_data)

    @objc.python_method
    @run_in_gui_thread
    def setRoutesResolved(self, routes):
        self.log_debug("setRoutesResolved: %s" % routes)
        self.routes = routes
        if not self.waitingForITunes and not self.waitingForLocalVideo:
            self.connectSession()

    @objc.python_method
    def contactWantsNoMediaRelay(self):
        candidates = [self.contact]
        try:
            candidates.append(NSApp.delegate().contactsWindowController.getFirstContactFromAllContactsGroupMatchingURI(self.remoteAOR))
        except Exception:
            pass
        for candidate in candidates:
            sip_contact = getattr(candidate, 'contact', None)
            if sip_contact is not None and getattr(sip_contact, 'no_mediaproxy', False):
                return True
        return False

    @objc.python_method
    def connectSession(self):
        if self.cancelled_during_dns_lookup:
            self.log_info("Session cancelled during DNS lookup")
            return

        if self.dealloc_timer is not None and self.dealloc_timer.isValid():
            self.dealloc_timer.invalidate()
            self.dealloc_timer = None

        if self.session is None:
            return

        streams = [s.stream for s in self.streamHandlers]
        target_uri = SIPURI.new(self.target_uri)
        if self.account is not BonjourAccount() and checkValidPhoneNumber(target_uri.user):
            user = target_uri.user.decode()
            try:
                idx = user.index(",")
            except ValueError:
                pass
            else:
                _dtmf_match_regexp = re.compile("^,[0-9,#\*]+$")
                if _dtmf_match_regexp.match(user[idx:]):
                    self.postdial_string = user[idx:]
                    target_uri.user = user[0:idx].encode()
                    self.log_info("Post dial string  set to %s" % self.postdial_string)

        self.log_info('Starting session to %s via %s' % (format_identity_to_string(target_uri, format='compact'), self.routes[0]))
        self.notification_center.add_observer(self, sender=self.session)
        
        extra_headers = []
        if self.session.account is not BonjourAccount() and self.session.account.pstn and self.session.account.pstn.asserted_identity:
            asserted_identity = str(self.session.account.pstn.asserted_identity)
            if not asserted_identity.startswith('sip:'):
                asserted_identity = 'sip:%s' % asserted_identity
            
            try:
                SIPURI.parse(asserted_identity)
            except SIPCoreError:
                message = "Bad PSTN asserted identity SIP URI: %s" % self.session.account.pstn.asserted_identity
                message = re.sub("%", "%%", message)
                NSRunAlertPanel(NSLocalizedString("Error", "Window title"), message, NSLocalizedString("OK", "Button title"), None, None)
            else:
                extra_headers.append(Header('P-Asserted-Identity', '<%s>' % asserted_identity))

        if self.session.account is not BonjourAccount():
            if getattr(self.session.account.rtp, 'no_mediaproxy', False):
                extra_headers.append(Header('X-No-MediaProxy', 'true'))
                self.log_info('Requesting no media relay (X-No-MediaProxy) per account setting')
            elif self.contactWantsNoMediaRelay():
                extra_headers.append(Header('X-No-MediaProxy', 'true'))
                self.log_info('Requesting no media relay (X-No-MediaProxy) per contact setting')

        contact_parameters = None
        if self.session.account is not BonjourAccount() and (self.is_conference or self.remote_focus or is_conference_uri(str(target_uri), self.session.account)):
            # our device id (RFC 5626 +sip.instance, as on REGISTER): the focus uses it as this endpoint's
            # participant_id, and the video room's gateway, told the same on join (Videoroom), knows this
            # chat leg is us and shows us neither twice nor, once we leave the video room, as a SIP caller
            instance_id = SIPSimpleSettings().instance_id
            if instance_id:
                contact_parameters = {'+sip.instance': '"<%s>"' % instance_id}
            # the room Join Conference offers first next time
            from ConferenceController import remember_conference
            remember_conference(self.target_uri, self.session.account)
        self.session.connect(ToHeader(target_uri), self.routes, streams, extra_headers=extra_headers, contact_parameters=contact_parameters)
        self.changeSessionState(STATE_CONNECTING)
        self.notification_center.post_notification("BlinkSessionWillStart", sender=self)

    @objc.python_method
    def transferSession(self, target, replaced_session_controller=None):
        if self.session is not None:
            target_uri = str(target)
            if '@' not in target_uri:
                target_uri = target_uri + '@' + self.account.id.domain
            if not target_uri.startswith(('sip:', 'sips:')):
                target_uri = 'sip:' + target_uri
            try:
                target_uri = SIPURI.parse(target_uri)
            except SIPCoreError:
                self.log_info("Bogus SIP URI for transfer %s" % target_uri)
            else:
                self.session.transfer(target_uri, replaced_session_controller.session if replaced_session_controller is not None else None)
                self.log_info("Outgoing transfer request to %s" % sip_prefix_pattern.sub("", str(target_uri)))

    @objc.python_method
    def _acceptTransfer(self):
        if self.session is not None:
            self.log_info("Transfer request accepted by user")
            try:
                self.session.accept_transfer()
            except IllegalDirectionError:
                pass
        self.transfer_window = None

    @objc.python_method
    def _rejectTransfer(self):
        if self.session is not None:
            self.log_info("Transfer request rejected by user")
            try:
                self.session.reject_transfer()
            except (IllegalDirectionError, IllegalStateError) as e:
                BlinkLogger().log_error(e)
        self.transfer_window = None

    @objc.python_method
    def reject(self, code, reason):
        if self.session is not None:
            try:
                self.session.reject(code, reason)
            except (IllegalDirectionError, IllegalStateError) as e:
                pass

    @objc.python_method
    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification.sender, notification.data)

    @objc.python_method
    def _NH_DNSLookupDidFail(self, lookup, data):
        self.log_info('DNS Lookup Failed')
        self.notification_center.remove_observer(self, sender=lookup)
        if host is None or host.default_ip is None:
            message = NSLocalizedString("No Internet connection", "Label")
        else:
            self.log_info("SIP DNS lookup for %s failed: %s" % (self.target_uri.host.decode(), data.error))
            message = 'DNS Lookup Failed'
        self.setRoutesFailed(message)

    @objc.python_method
    def _NH_DNSLookupDidSucceed(self, lookup, data):
        self.log_debug('DNS Lookup Succeeded')
        self.notification_center.remove_observer(self, sender=lookup)
        result_text = ', '.join(('%s:%s ( %s %s)' % (result.address, result.port, result.transport.upper(), result.tls_name) for result in data.result))
        self.log_info("DNS lookup for %s succeeded: %s" % (self.target_uri.host.decode(), result_text))
        routes = data.result
        if not routes:
            self.setRoutesFailed("No routes found")
        else:
            self.setRoutesResolved(routes)

    @objc.python_method
    def _NH_SystemWillSleep(self, sender, data):
        self.end()

    @objc.python_method
    def _NH_MusicPauseDidExecute(self, sender, data):
        if not self.waitingForITunes:
            return

        self.waitingForITunes = False

        if self.routes:
            self.connectSession()

    @objc.python_method
    def _NH_BlinkLocalVideoReady(self, sender, data):
        self.waitingForLocalVideo = False
        if not self.ended and not self.isActive():
            self.lookup_destination(self.target_uri)

    def musicTimer_(self, timer):
        if not self.waitingForITunes:
            return

        self.waitingForITunes = False
        if self.routes:
            self.connectSession()

    @objc.python_method
    def record_codec(self, stream_type, codec, sample_rate=None):
        """Note the codec a media stream started with, for the call record.

        The raw SDP name ('opus', 'H264'), not the display spelling: the
        record is read by other clients, which pretty-print it themselves.
        Called again if the stream restarts, so the last negotiation wins.
        """
        if not codec:
            return
        if self.codecs is None:
            self.codecs = {}
        entry = {'name': str(codec)}
        if sample_rate:
            entry['sampleRate'] = int(sample_rate)
        self.codecs[stream_type] = entry

    @objc.python_method
    def _NH_SIPSessionGotRingIndication(self, sender, data):
        self.notification_center.post_notification("BlinkSessionGotRingIndication", sender=self)

    @objc.python_method
    def _NH_SIPSessionWillStart(self, sender, data):
        self.try_next_hop = False
        self.call_id = sender._invitation.call_id
        self.log_info("Session with call id %s will start" % self.call_id)
        if self.session.remote_focus:
            self.remote_focus = True
            self.remote_focus_log = True
        else:
            # Remove any invited participants as the remote party does not support conferencing
            for item in self.invited_participants:
                item.destroy()
            self.invited_participants = []
            self.conference_shared_files = []

    @objc.python_method
    def _NH_SIPSessionDidStart(self, sender, data):
        self.try_next_hop = False
        self._audio_only_fallback = False     # a later call on this controller may fall back again
        self.transport = '%s:%s' % (self.session.transport, self.session.peer_address)
        self.log_info("Next SIP hop is %s" % self.transport)
        self.notification_center.discard_observer(self, name='SIPInvitationChangedState', sender=self.session._invitation)
        self.notification_center.add_observer(self, sender=self.session._invitation)
        self.mustCloseAudioDrawer = True
        self.changeSessionState(STATE_CONNECTED)
        self.log_info("Session started with %s" % ", ".join(stream.type for stream in data.streams))
        if self.session.remote_focus:
            self.log_info("Remote party is a conference focus (isfocus in its Contact), subscribing to its conference-info")
        elif self.is_conference:
            self.log_info("Remote party is not a conference focus (no isfocus in its Contact), no conference-info subscription")
        if self.session.direction == 'incoming' and any(stream.type == 'audio' for stream in data.streams):
            # Accepted call on the dead built-in mic: the call goes on, but
            # the user is told and offered another microphone.
            cwc = NSApp.delegate().contactsWindowController
            NSApp.delegate().performSelectorOnMainThread_withObject_waitUntilDone_("callObject:", cwc.warnAcceptedCallWithoutMicrophone, False)
        if len(data.streams) == 1 and data.streams[0].type == 'audio':
            NSApp.delegate().contactsWindowController.showAudioDrawer()
            self.mustCloseAudioDrawer = False

        if self.session.transport == 'tls':
            try:
                sig = self.encryption['signaling']
            except KeyError:
                self.encryption['signaling'] = {}
            
            self.encryption['signaling']['type'] = 'TLS'

        videoroom_invited = getattr(self, 'videoroom_invited', ())
        for contact in self.invited_participants:
            if contact.uri not in videoroom_invited:
                self.session.conference.add_participant(contact.uri)

        self.notification_center.post_notification("BlinkSessionDidStart", sender=self)

        if self.session.direction == 'incoming' and getattr(self.session, 'blink_video_room', None) and any(stream.type == 'chat' for stream in data.streams):
            from util import call_later
            call_later(1.0, self.offerVideoRoom)

    # The focus invited us with X-Video-Room: sylkrtc (SylkServer's webrtcgateway put
    # ;video-room=sylkrtc in the REFER of the inviter, who is in the room's video room): once
    # audio and chat are up, ask whether to add video by joining the video room over sylkrtc.
    # Yes: audio and video move there (drop_sip_audio), the chat stays on this session.
    # No: nothing changes.
    @objc.python_method
    def offerVideoRoom(self):
        protocol = getattr(self.session, 'blink_video_room', None) if self.session is not None else None
        if protocol != 'sylkrtc' or getattr(self, 'video_room_offered', False):
            return
        if getattr(self, 'finished', False) or self.state != STATE_CONNECTED or not self.hasStreamOfType('chat'):
            return
        self.video_room_offered = True
        from WebRTCSupport import active_videoroom, join_video_conference, room_video
        sip_room = '%s@%s' % (self.target_uri.user.decode(), self.target_uri.host.decode())
        if active_videoroom(sip_room) is not None:
            return                      # already in it
        video = room_video(sip_room, self.account)
        if video is None:
            self.log_info("Room %s has video over sylkrtc, but this account cannot join video rooms" % sip_room)
            return
        # the video room has the focus address, or what the server's configuration says (RoomTarget)
        video_uri, room_target = video
        video_room = video_uri
        from AppKit import NSAlert
        alert = NSAlert.alloc().init()
        alert.setMessageText_(NSLocalizedString("Add video?", "Window title"))
        alert.setInformativeText_(NSLocalizedString("The conference %s has video. Switch to its video room? Audio and video move there, the chat stays here.", "Label") % video_room)
        alert.addButtonWithTitle_(NSLocalizedString("Switch to Video", "Button title"))
        alert.addButtonWithTitle_(NSLocalizedString("Stay without Video", "Button title"))
        NSApp.activateIgnoringOtherApps_(True)
        if alert.runModal() != 1000:      # NSAlertFirstButtonReturn
            self.log_info("Staying in %s without video" % self.remoteAOR)
            return
        if getattr(self, 'finished', False) or self.state != STATE_CONNECTED:
            return
        self.log_info("Switching %s to the video room %s" % (self.remoteAOR, video_uri))
        session = join_video_conference(self.account, video_uri, audio=self.hasStreamOfType('audio'), video=True, target=room_target)
        if session is None:
            self.log_error("Could not join the video room %s, staying without video" % video_uri)
            return
        if active_videoroom(self.remoteAOR) is not session:
            # the server's configuration gave the video room another address than this session's
            # MSRP switch: tie them, so the room finds its chat here and our SIP audio goes
            from WebRTCSupport import drop_sip_audio
            session.sip_room = sip_room
            drop_sip_audio(session)

    @objc.python_method
    def _NH_SIPSessionWillEnd(self, sender, data):
        self.try_next_hop = False
        self.log_info("Session will end %sly" % data.originator)
        self.endingBy = data.originator
        if self.transfer_window is not None:
            self.transfer_window.close()
            self.transfer_window = None
        self.notification_center.post_notification("BlinkSessionWillEnd", sender=self)

    @objc.python_method
    def _NH_SIPSessionDidFail(self, sender, data):
        try:
            self.call_id = sender._invitation.call_id
        except AttributeError:
            self.call_id = ''
        try:
            self.to_tag = sender._invitation.to_header.parameters['tag']
        except (KeyError, AttributeError):
            self.to_tag = ''
        try:
            self.from_tag = sender._invitation.from_header.parameters['tag']
        except (KeyError, AttributeError):
            self.from_tag = ''

        if data.failure_reason == 'Unknown error 61':
            status = NSLocalizedString("Connection refused", "Label")
            self.failureReason = data.failure_reason
        elif data.reason == 'Server error occurred (1/SL)':
            status = NSLocalizedString("Server error", "Label")
            self.failureReason = 'Server error'
        elif data.failure_reason != 'user request':
            status = "%s" % data.failure_reason
            self.failureReason = status
        elif data.reason:
            status = "%s" % data.reason
            self.failureReason = data.reason
        else:
            status = NSLocalizedString("Session Failed", "Label")
            if data.code:
                status += ' (%s)' % data.code
            self.failureReason = "failed"

        self.log_info("Session cancelled by %s" % data.originator if data.code == 487 else "Session failed %sly: %s, %s (%s)" % (data.originator or 'loca', data.reason, data.failure_reason, data.code))
        from MSRPDiagnostics import explain_msrp_failure, looks_like_msrp_failure
        if data.code != 487 and looks_like_msrp_failure(data.reason, data.failure_reason):
            explain_msrp_failure(self.remoteAOR, data.failure_reason or data.reason, session=sender)
        
        if data.code != 487:
            if data.code == 408 and sender.direction == 'outgoing':
                # the callee never picked up: not a failure (cf. the
                # "Unanswered call" bubble in MessageHost.call_outcome)
                nc_title = NSLocalizedString("No answer", "Notification title")
                nc_body = ''
            else:
                nc_title = 'Call failed'
                nc_body = '%s (%s)' % (data.reason, data.code)
            NSApp.delegate().gui_notify(nc_title, nc_body, subtitle=format_identity_to_string(self.target_uri))

        must_retry = False
        if self.routes is not None and len(self.routes) > 1 and self.retries < 2:
            if data.code == 408 and data.originator == 'local':
                must_retry = True
            elif data.code >= 500 and data.code < 600:
                must_retry = True
                    
            self.retries += 1

        if not must_retry:
            self.try_next_hop = False

            log_data = NotificationData(originator=data.originator, direction=sender.direction, target_uri=format_identity_to_string(self.target_uri, check_contact=True), timestamp=datetime.now(), code=data.code, reason=data.reason, failure_reason=self.failureReason, streams=self.streams_log, focus=self.remote_focus_log, participants=self.participants_log, call_id=self.call_id, from_tag=self.from_tag, to_tag=self.to_tag)
            self.notification_center.post_notification("BlinkSessionDidFail", sender=self, data=log_data)

        self.changeSessionState(STATE_FAILED, status)

        if self.info_panel is not None and self.info_panel.window.isVisible():
            self.info_panel_was_visible = True
            self.info_panel_last_frame = self.info_panel.window.frame()

        oldSession = self.session

        self.notification_center.post_notification("BlinkConferenceGotUpdate", sender=self)
        self.notification_center.discard_observer(self, name='SIPInvitationChangedState', sender=getattr(sender, '_invitation', None))
        self.notification_center.remove_observer(self, sender=sender)

        # redirect
        if data.code in (301, 302) and data.redirect_identities:
            redirect_to = data.redirect_identities[0].uri
            addr = "%s@%s" % (redirect_to.user, redirect_to.host)
            ret = NSRunAlertPanel(NSLocalizedString("Redirect Call", "Window title"),
                  NSLocalizedString("The remote party has redirected his calls to %s.\nWould you like to call this address?", "Label") % addr,
                  NSLocalizedString("Call", "Button title"), NSLocalizedString("Cancel", "Button title"), None)

            if ret == NSAlertDefaultReturn:
                target_uri = SIPURI.new(redirect_to)

                self.remoteIdentity = target_uri
                self.target_uri = target_uri

                self._restarting_call = True
                try:
                    if len(oldSession.proposed_streams) == 1:
                        self.startSessionWithStreamOfType(oldSession.proposed_streams[0].type)
                    else:
                        self.startCompositeSessionWithStreamsOfTypes([s.type for s in oldSession.proposed_streams])
                finally:
                    self._restarting_call = False

        # an outgoing video call that failed locally on the camera: the same call without video, once
        elif self._audioOnlyRetry(sender, data, oldSession) is not None:
            retry = self._audioOnlyRetry(sender, data, oldSession)
            self.log_info("The video call to %s failed on the camera (%s): calling again with audio only"
                          % (self.target_uri, data.failure_reason))
            self._audio_only_fallback = True
            if len(retry) == 1:
                self.startSessionWithStreamOfType(retry[0])
            else:
                self.startCompositeSessionWithStreamsOfTypes(retry)

        # local timeout while we have an alternative route
        elif must_retry:
            self.log_info('Trying an alternative route...')
            self.routes.pop(0)
            self._restarting_call = True
            try:
                if len(oldSession.proposed_streams) == 1:
                    self.startSessionWithStreamOfType(oldSession.proposed_streams[0].type)
                else:
                    self.startCompositeSessionWithStreamsOfTypes([s.type for s in oldSession.proposed_streams])
            finally:
                self._restarting_call = False

    @objc.python_method
    def _audioOnlyRetry(self, sender, data, session):
        """The streams to call again with when an outgoing video call failed locally on
        the camera (it could not be attached when the media started): the same call
        without video. None for any other failure, and for the retry itself."""
        if sender.direction != 'outgoing' or getattr(self, '_audio_only_fallback', False) or session is None:
            return None
        types = [stream.type for stream in (session.proposed_streams or [])]
        if 'video' not in types:
            return None
        if data.originator != 'local' or data.code:
            return None
        failure = (data.failure_reason or '').lower()
        if not (failure.startswith('video media stream')
                or (failure.startswith('sip core error') and ('video' in failure or 'camera' in failure))):
            return None
        types = [stype for stype in types if stype != 'video']
        if 'audio' not in types:
            types.insert(0, 'audio')
        return types

    @objc.python_method
    def _store_sylk_zrtp_state(self, state, sas, installed_streams, failed_streams):
        """Track per-stream Sylk-ZRTP state under self.encryption so the
        Call Info panel can surface it alongside the SRTP/SDES line. We
        store a separate dict per stream type so an H264 video that's
        SDES-only can coexist with an OPUS audio that's Sylk-ZRTP-active
        in the same session.
        """
        # Touch the dict so SessionInfoController can read either stream's
        # state without KeyError. Always reset both to None first so a
        # state regression (e.g. key-active → failed) is reflected.
        for stype in ('audio', 'video'):
            self.encryption.setdefault(stype, {})['sylk_zrtp'] = None
            self.encryption[stype]['sylk_zrtp_sas'] = None
        if state == 'key-active' and installed_streams:
            for entry in installed_streams:
                try:
                    typ, codec, vp = entry
                except (TypeError, ValueError):
                    continue
                if typ not in ('audio', 'video'):
                    continue
                self.encryption.setdefault(typ, {})['sylk_zrtp'] = 'active'
                self.encryption[typ]['sylk_zrtp_sas'] = sas
                self.encryption[typ]['sylk_zrtp_suite'] = 'AES-128-GCM'
        elif state in ('probing', 'key-agreed'):
            for stype in ('audio', 'video'):
                self.encryption.setdefault(stype, {})['sylk_zrtp'] = state
                self.encryption[stype]['sylk_zrtp_sas'] = sas
        elif state == 'failed':
            for stype in ('audio', 'video'):
                self.encryption.setdefault(stype, {})['sylk_zrtp'] = 'failed'
                self.encryption[stype]['sylk_zrtp_sas'] = None
        # Notify any observer (SessionInfoController/Call Info panel) that
        # the encryption description should be re-rendered. Sender is
        # `self` so observers that already watch the Blink SessionController
        # pick it up without extra wiring.
        try:
            self.log_info("Sylk-ZRTP _store_sylk_zrtp_state: state=%s audio_zrtp=%s video_zrtp=%s — posting BlinkSessionSylkZRTPStateChanged"
                          % (state,
                             self.encryption.get('audio', {}).get('sylk_zrtp'),
                             self.encryption.get('video', {}).get('sylk_zrtp')))
            self.notification_center.post_notification(
                "BlinkSessionSylkZRTPStateChanged", sender=self,
                data=NotificationData(state=state, sas=sas,
                                      installed_streams=installed_streams or [],
                                      failed_streams=failed_streams or []))
        except Exception as e:
            try:
                self.log_info("Sylk-ZRTP _store_sylk_zrtp_state post failed: %s" % e)
            except Exception:
                pass

    @objc.python_method
    def _NH_SIPSessionSylkZRTPStateChanged(self, sender, data):
        # Sylk-flavoured ZRTP-over-MESSAGE state transitions surfaced by
        # the SDK. 'key-active' is the cue media is actually being
        # AEAD-encrypted (the install on the underlying RTPTransport
        # succeeded); 'key-agreed' only means the keys were derived but
        # the install may still have failed silently — in that case the
        # SDK posts 'failed' with per-stream failure reasons.
        state = getattr(data, 'state', None)
        sas = getattr(data, 'sas', None)
        installed = getattr(data, 'installed_streams', None) or []
        failed_streams = getattr(data, 'failed_streams', None) or []
        # Stash per-stream state on self.encryption + re-broadcast as a
        # Blink-level notification so the Call Info panel can refresh.
        self._store_sylk_zrtp_state(state, sas, installed, failed_streams)
        if state == 'key-agreed':
            sas = getattr(data, 'sas', None)
            if sas:
                self.log_info("Sylk-ZRTP key agreed — SAS: %s" % sas)
            else:
                self.log_info("Sylk-ZRTP key agreed")
        elif state == 'key-active':
            installed = getattr(data, 'installed_streams', None) or []
            failed = getattr(data, 'failed_streams', None) or []
            install_desc_parts = []
            for entry in installed:
                try:
                    typ, codec, vp = entry
                    install_desc_parts.append('%s(%s,prefix=%d)' % (typ, codec, vp))
                except (TypeError, ValueError):
                    install_desc_parts.append(repr(entry))
            if install_desc_parts:
                self.log_info("Sylk-ZRTP active — media now end-to-end encrypted (AES-128-GCM) — installed on: %s"
                              % ', '.join(install_desc_parts))
            else:
                self.log_info("Sylk-ZRTP active — media is now end-to-end encrypted (AES-128-GCM)")
            for entry in failed:
                try:
                    typ, codec, reason = entry
                    self.log_info("Sylk-ZRTP note — %s stream stayed plain (codec=%s): %s" % (typ, codec, reason))
                except (TypeError, ValueError):
                    self.log_info("Sylk-ZRTP note — stream stayed plain: %r" % (entry,))
        elif state == 'failed':
            reason = getattr(data, 'error', None) or getattr(data, 'reason', '')
            failed = getattr(data, 'failed_streams', None) or []
            self.log_info("Sylk-ZRTP handshake failed%s" % ((': ' + reason) if reason else ''))
            for typ, codec, why in failed:
                self.log_info("Sylk-ZRTP    %s stream (codec=%s) — %s" % (typ, codec, why))
        elif state == 'probing':
            role = getattr(data, 'role', '?')
            self.log_info("Sylk-ZRTP handshake started (role=%s)" % role)

    @objc.python_method
    def _NH_SIPSessionNewOutgoing(self, session, data):
        self.log_info("Proposed media: %s" % ', '.join([s.type for s in data.streams]))
        # the INVITE's state changes, to log the SDP it carries once sent (_NH_SIPInvitationChangedState);
        # from SIPSessionDidStart on the invitation is observed for all its notifications
        invitation = getattr(session, '_invitation', None)
        if invitation is not None and any(s.type == 'video' for s in data.streams):
            self.notification_center.add_observer(self, name='SIPInvitationChangedState', sender=invitation)
        # Surface the per-media codec preference lists too, so the RTP /
        # SIP info window shows what we actually offered (not just the
        # media types).  The "selected" side gets logged later from
        # VideoController._log_negotiated_video_fmtp /
        # AudioController._NH_MediaStreamDidStart once the answer comes
        # back, so a triage user can compare offer vs. answer in one
        # log file without cross-referencing settings or the SDP trace.
        try:
            from sipsimple.configuration.settings import SIPSimpleSettings
            settings = SIPSimpleSettings()
            stream_types = {s.type for s in data.streams}
            if 'audio' in stream_types:
                audio_list = list(settings.rtp.audio_codec_list or [])
                if any(s.type == 'audio' and getattr(s, 'stereo', False) for s in data.streams):
                    # a stereo call (StereoCalls.py): the stream offers only the codecs that carry stereo
                    audio_list = [codec for codec in audio_list if codec.lower() == 'opus'] or ['opus']
                    audio_list[0] += ' (stereo=1; sprop-stereo=1)'
                self.log_info("Proposed audio codecs: %s" % (', '.join(audio_list) if audio_list else '(none)'))
            if 'video' in stream_types:
                video_list = list(settings.rtp.video_codec_list or [])
                self.log_info("Proposed video codecs: %s" % (', '.join(video_list) if video_list else '(none)'))
                # Surface the H.264 profile / level the user (or the
                # startup pinning code in BlinkAppDelegate) has set, so
                # the log file shows what we'll advertise in the
                # m=video fmtp line.
                profile = getattr(settings.video.h264, 'profile', '?')
                level = getattr(settings.video.h264, 'level', '?')
                resolution = settings.video.resolution
                framerate = settings.video.framerate
                max_bitrate = settings.video.max_bitrate
                self.log_info(
                    "Proposed video options: H.264 profile=%s level=%s, "
                    "resolution=%sx%s, framerate=%s fps, max_bitrate=%s"
                    % (profile, level,
                       resolution[0] if resolution else '?',
                       resolution[1] if resolution else '?',
                       framerate,
                       ('%s Mbps' % max_bitrate) if max_bitrate else 'auto'))
        except Exception as e:
            self.log_info("Could not log proposed codec lists: %s" % e)
        # Log the account-level RTP encryption configuration as it stands
        # at the moment we send the INVITE.  Janus / Sylk WebRTC only
        # accept SDES-keyed SRTP; if the user expects "Disabled" but the
        # account actually stores key_negotiation=sdes_optional (the UI
        # dropdown label is misleading in some Blink versions), this line
        # makes the discrepancy visible BEFORE any RTP flows, so a triage
        # user can correlate "the call worked" / "the call didn't work"
        # with the actual stored policy and not the UI label.
        try:
            account = self.account
            rtp_enc = getattr(getattr(account, 'rtp', None), 'encryption', None)
            if rtp_enc is None:
                self.log_info("Account RTP encryption: n/a (BonjourAccount?)")
            else:
                enabled = getattr(rtp_enc, 'enabled', False)
                key_neg = getattr(rtp_enc, 'key_negotiation', None) or '(unset)'
                self.log_info(
                    "Account RTP encryption: enabled=%s, key_negotiation=%s"
                    % (enabled, key_neg))
        except Exception as e:
            self.log_info("Could not log RTP encryption setting: %s" % e)

    @objc.python_method
    def _NH_SIPSessionDidEnd(self, sender, data):
        self.retries = 0

        self.transport = None
        self.call_id = sender._invitation.call_id
        try:
            self.to_tag = sender._invitation.to_header.parameters['tag']
        except KeyError:
            self.to_tag= ''
        try:
            self.from_tag = sender._invitation.from_header.parameters['tag']
        except KeyError:
            self.from_tag = ''

        self.conference_info = None
        self.log_info("Session ended")
        self.changeSessionState(STATE_FINISHED, data.originator)
        log_data = NotificationData(timestamp=datetime.now(), target_uri=format_identity_to_string(self.target_uri, check_contact=True), streams=self.streams_log, focus=self.remote_focus_log, participants=self.participants_log, call_id=self.call_id, from_tag=self.from_tag, to_tag=self.to_tag)
        self.notification_center.post_notification("BlinkSessionDidEnd", sender=self, data=log_data)
        self.notification_center.post_notification("BlinkConferenceGotUpdate", sender=self)
        self.notification_center.post_notification("BlinkSessionDidProcessTransaction", sender=self)
        self.notification_center.discard_observer(self, sender=sender._invitation)
        self.notification_center.discard_observer(self, name='SIPInvitationChangedState', sender=sender._invitation)
        self.notification_center.remove_observer(self, sender=sender)

    @objc.python_method
    def _NH_SIPSessionGotProvisionalResponse(self, sender, data):
        if data.code != 180:
            if data.code == 183:
                self.notification_center.post_notification("BlinkSessionStartedEarlyMedia", sender=self)
            else:
                self.log_info("Got provisional response %s: %s" %(data.code, data.reason))
            log_data = NotificationData(timestamp=datetime.now(), reason=data.reason, code=data.code)
            self.notification_center.post_notification("BlinkSessionGotProvisionalResponse", sender=self, data=log_data)

    @objc.python_method
    def _NH_SIPSessionDidChangeHoldState(self, session, data):
        self.notification_center.post_notification("BlinkSessionDidChangeHoldState", sender=self, data=data)

    @objc.python_method
    def _NH_SIPSessionNewProposal(self, session, data):
        self.inProposal = True
        self.proposalOriginator = data.originator

        if data.originator != "local":
            stream_names = ', '.join(stream.type for stream in data.proposed_streams)
            self.log_info("Received %s proposal" % stream_names)
            streams = data.proposed_streams

            settings = SIPSimpleSettings()
            stream_type_list = list(set(stream.type for stream in streams))

            if not self.sessionControllersManager.isProposedMediaTypeSupported(streams, session):
                self.log_info("Unsupported media type, proposal rejected")
                session.reject_proposal()
                return

            if self.contact and self.contact.auto_answer:
                accepted_streams = streams
                if "video" in stream_type_list and not settings.video.enable_when_auto_answer:
                    accepted_streams = [s for s in streams if s.type not in ("video")]
                else:
                    accepted_streams = streams

                if accepted_streams:
                    stream_type_list = list(set(stream.type for stream in accepted_streams))
                    self.log_info("Automatically accepting addition of %s streams for established session from %s" % (",".join(stream_type_list), format_identity_to_string(session.remote_identity)))
                    self.acceptIncomingProposal(accepted_streams)
                    return

            if stream_type_list == ['chat'] and 'audio' in (s.type for s in session.streams):
                self.log_info("Automatically accepting chat for established audio call from %s" % format_identity_to_string(session.remote_identity))
                self.acceptIncomingProposal(streams)
                return

            if session.account is BonjourAccount():
                if stream_type_list == ['chat']:
                    self.log_info("Automatically accepting addition of chat session from %s" % format_identity_to_string(session.remote_identity))
                    self.acceptIncomingProposal(streams)
                    return
                elif 'audio' in stream_type_list and session.account.audio.auto_accept:
                    session_manager = SessionManager()
                    have_audio_call = any(s for s in session_manager.sessions if s is not session and s.streams and 'audio' in (stream.type for stream in s.streams))
                    if not have_audio_call:
                        accepted_streams = [s for s in streams if s.type in ("audio", "chat")]
                        self.log_info("Automatically accepting addition of audio and chat session from %s" % format_identity_to_string(session.remote_identity))
                        self.acceptIncomingProposal(accepted_streams)
                        return
                elif 'video' in stream_type_list and session.account.audio.auto_accept and settings.video.enable_when_auto_answer:
                    session_manager = SessionManager()
                    self.log_info("Automatically accepting addition of video session from %s" % format_identity_to_string(session.remote_identity))
                    accepted_streams = [s for s in streams if s.type in ("video")]
                    self.acceptIncomingProposal(accepted_streams)
                    return

            if self.contact:
                if settings.chat.auto_accept and stream_type_list == ['chat']:
                    self.log_info("Automatically accepting chat session from %s" % format_identity_to_string(session.remote_identity))
                    self.acceptIncomingProposal(streams)
                    return
                elif settings.file_transfer.auto_accept and stream_type_list == ['file-transfer']:
                    self.log_info("Automatically accepting file transfer from %s" % format_identity_to_string(session.remote_identity))
                    self.acceptIncomingProposal(streams)
                    return

            try:
                session.send_ring_indication()
            except IllegalStateError as e:
                self.log_info("IllegalStateError: %s" % e)
                return
            else:
                self.sessionControllersManager.alertPanel.addIncomingStreamProposal(session, streams)
                self.sessionControllersManager.alertPanel.show()

            # needed to temporarily disable the Chat Window toolbar buttons
            self.notification_center.post_notification("BlinkGotProposal", sender=self)

    @objc.python_method
    def _NH_SIPSessionProposalRejected(self, sender, data):
        self.inProposal = False
        self.proposalOriginator = None
        self.log_info("Proposal cancelled" if data.code == 487 else "Proposal was rejected: %s (%s)"%(data.reason, data.code))

        log_data = NotificationData(timestamp=datetime.now(), reason=data.reason, code=data.code, proposed_streams=data.proposed_streams)
        self.notification_center.post_notification("BlinkProposalGotRejected", sender=self, data=log_data)
        if data.code > 500:
            self.notification_center.post_notification("BlinkProposalFailed", sender=self, data=log_data)

        for stream in data.proposed_streams:
            if stream == self.cancelledStream:
                self.cancelledStream = None
            if stream.type == "chat":
                self.log_info("Removing chat stream")
                handler = self.streamHandlerForStream(stream)
                if handler:
                    handler.changeStatus(STREAM_FAILED, data.reason)
            elif stream.type == "audio":
                self.log_info("Removing audio stream")
                handler = self.streamHandlerForStream(stream)
                if handler:
                    handler.changeStatus(STREAM_FAILED, data.reason)
            elif stream.type == "video":
                self.log_info("Removing video stream")
                handler = self.streamHandlerForStream(stream)
                if handler:
                    handler.changeStatus(STREAM_FAILED, data.reason)
                if self.video_consumer == 'standalone':
                    NSApp.delegate().contactsWindowController.showWindow_(None)
                    NSApp.delegate().contactsWindowController.showAudioDrawer()
            else:
                self.log_info("Got reject proposal for unhandled stream type: %r" % stream.type)

        # notify Chat Window controller to update the toolbar buttons
        self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)

    @objc.python_method
    def _NH_SIPSessionProposalAccepted(self, sender, data):
        self.inProposal = False
        self.proposalOriginator = None
        self.log_info("Proposal accepted")
        for stream in data.accepted_streams:
            handler = self.streamHandlerForStream(stream)
            if not handler and self.cancelledStream == stream:
                self.log_info("Cancelled proposal for %s was accepted by remote, removing stream" % stream)
                try:
                    self.session.remove_stream(stream)
                    self.cancelledStream = None
                except IllegalStateError as e:
                    self.log_info("IllegalStateError: %s" % e)
        # notify by Chat Window controller to update the toolbar buttons
        self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)
        log_data = NotificationData(timestamp=datetime.now(), accepted_streams=data.accepted_streams)
        self.notification_center.post_notification("BlinkProposalAccepted", sender=self, data=log_data)

    @objc.python_method
    def _NH_SIPSessionHadProposalFailure(self, sender, data):
        self.inProposal = False
        self.proposalOriginator = None
        self.log_info("Proposal failure: %s" % data.failure_reason)

        log_data = NotificationData(timestamp=datetime.now(), failure_reason=data.failure_reason, proposed_streams=data.proposed_streams)
        self.notification_center.post_notification("BlinkProposalDidFail", sender=self, data=log_data)

        for stream in data.proposed_streams:
            if stream == self.cancelledStream:
                self.cancelledStream = None
            self.log_info("Removing %s stream" % stream.type)
            handler = self.streamHandlerForStream(stream)
            if handler:
                handler.changeStatus(STREAM_FAILED, data.failure_reason)

        # notify Chat Window controller to update the toolbar buttons
        self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)

    @objc.python_method
    def _NH_SIPInvitationChangedState(self, sender, data):
        # an INVITE or re-INVITE (video added, hold, ...) just sent: the video codecs exactly as in its SDP
        sent_invite = data.state == 'outgoing' and data.prev_state != 'outgoing'
        sent_reinvite = getattr(data, 'sub_state', None) == 'sent_proposal' and getattr(data, 'prev_sub_state', None) != 'sent_proposal'
        if sent_invite or sent_reinvite:
            try:
                for line in offered_video_sdp_lines(sender.sdp.proposed_local):
                    self.log_info(line)
            except Exception as e:
                self.log_info('Proposed video SDP: cannot read it (%s)' % e)
        if data.prev_state != data.state:
            self.log_debug('Invitation changed state %s -> %s' % (data.prev_state, data.state))
        if hasattr(data, 'sub_state'):
            self.log_debug('Invitation changed substate to %s' % data.sub_state)
            self.sub_state = data.sub_state
            if self.sub_state == 'normal':
                self.inProposal = False
            self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)

    @objc.python_method
    def _NH_SIPSessionDidProcessTransaction(self, sender, data):
        self.notification_center.post_notification("BlinkSessionDidProcessTransaction", sender=self, data=data)

    @objc.python_method
    def _NH_SIPSessionDidRenegotiateStreams(self, sender, data):
        self.inProposal = False
        self.proposalOriginator = None
        if not sender.streams:
            self.log_info("Ending session without streams")
            self.end()

        if data.originator == "remote":
            for stream in data.removed_streams:
                self.log_debug("%s stream removed by remote party" % stream.type.title())

            video_removed = any(stream for stream in data.removed_streams if isinstance(stream, VideoStream))
            if video_removed:
                self.notification_center.post_notification("VideoRemovedByRemoteParty", sender=self, data=data)

        self.notification_center.post_notification("BlinkDidRenegotiateStreams", sender=self, data=data)
        self.notification_center.post_notification("BlinkStreamHandlersChanged", sender=self)

    @objc.python_method
    def isConferenceBridgeUser(self, user):
        """True for conference-info users that are server-side bridge
        components (e.g. the sylk-janus-audio-bridge leg) rather than
        real participants. They must not be shown in the participants
        lists of the chat and audio views."""
        try:
            # the bridge joins the room using the room URI itself as its identity
            uri = sip_prefix_pattern.sub("", str(user.entity)).lower()
            if uri == self.remoteAOR.lower():
                return True

            # the bridge marks itself with ;app=sylk-janus-audio-bridge in its
            # Contact URI, republished as the endpoint entity in conference-info
            for endpoint in user:
                entity = str(getattr(endpoint, 'entity', '') or '').lower()
                if 'sylk-janus-audio-bridge' in entity:
                    return True

            # a bridge role may also be advertised on the user element
            roles = getattr(user, 'roles', None)
            if roles is not None and any(str(role).lower() == 'bridge' for role in roles):
                return True
        except Exception:
            pass

        return False

    @objc.python_method
    def _logConferenceStereo(self, info):
        """The room's stereo and who joined it in stereo or mono (SylkServer: agp-conf:stereo, agp-conf:audio_stereo), when
        it changes; also shown in the RTP tab of the debug window."""
        try:
            import ConferenceDevices
            if not ConferenceDevices.room_stereo(info):
                text = 'Conference stereo: mono room'
            else:
                stereo, mono = [], []
                for user in info.users:
                    audio = [endpoint for endpoint in user if any(media.media_type == 'audio' for media in endpoint)]
                    if not audio:
                        continue
                    uri = sip_prefix_pattern.sub("", str(user.entity))
                    (stereo if any(ConferenceDevices._flag(endpoint, 'audio_stereo') for endpoint in audio) else mono).append(uri)
                text = 'Conference stereo: stereo room, in stereo: %s; in mono: %s' % (', '.join(stereo) or 'none', ', '.join(mono) or 'none')
        except Exception as e:
            text = 'Conference stereo: cannot tell (%s)' % e
        if text != getattr(self, '_logged_conference_stereo', None):
            self._logged_conference_stereo = text
            self.log_info(text)

    @objc.python_method
    def _NH_SIPSessionGotConferenceInfo(self, sender, data):
        try:
            self._applyConferenceInfo(data)
        except Exception:
            self.log_error("Cannot apply conference-info: %s" % traceback.format_exc())

    @objc.python_method
    def _applyConferenceInfo(self, data):
        # Skip processing if session has ended
        if self.state == STATE_FINISHED:
            return

        users = [sip_prefix_pattern.sub("", str(user.entity)) for user in data.conference_info.users]
        if users != getattr(self, '_logged_conference_users', None):
            self._logged_conference_users = users
            info = data.conference_info
            import ConferenceDevices
            stereo = ', stereo room' if ConferenceDevices.room_stereo(info) else ''
            self.log_info("Conference-info version %s, state %s%s, %d users: %s" % (info.version, info.state, stereo, len(users), ", ".join(users)))
        self._logConferenceStereo(data.conference_info)
        self.pending_removal_participants = set()
        self.failed_to_join_participants = {}
        self.conference_shared_files = []

        # Hide server-side bridge components from the participant list,
        # they are plumbing, not real participants
        bridge_users = [user for user in data.conference_info.users if self.isConferenceBridgeUser(user)]
        # the SSRC of the bridge's audio (<src-id>) is the video room's mix: the level of the WebRTC
        # participants in the RFC 6465 levels the focus sends (ConferenceLevels)
        from ConferenceLevels import media_ssrcs
        self.conference_bridge_ssrcs = set().union(*(media_ssrcs(user) for user in bridge_users)) if bridge_users else set()
        for user in bridge_users:
            self.log_debug("Hiding conference bridge participant %s" % user.entity)
            data.conference_info.users.remove(user)

        self.conference_info = data.conference_info
        if data.conference_info.conference_description.subject is not None:
            self.subject = data.conference_info.conference_description.subject.value
        else:
            self.subject = None

        remote_conference_has_audio = any(media.media_type == 'audio' for media in chain(*chain(*(user for user in self.conference_info.users))))

        if remote_conference_has_audio and not self.remote_conference_has_audio:
            self.notification_center.post_notification("ConferenceHasAddedAudio", sender=self)
        self.remote_conference_has_audio = remote_conference_has_audio

        for user in data.conference_info.users:
            uri = sip_prefix_pattern.sub("", str(user.entity))
            # save uri for accounting purposes
            if uri != self.account.id:
                self.participants_log.add(uri)

            # remove invited participants that joined the conference
            try:
                contact = next((contact for contact in self.invited_participants if uri == contact.uri))
            except StopIteration:
                pass
            else:
                self.invited_participants.remove(contact)
                contact.destroy()

        if data.conference_info.conference_description.resources is not None and data.conference_info.conference_description.resources.files is not None:
            for file in data.conference_info.conference_description.resources.files:
                self.conference_shared_files.append(file)

        # notify controllers who need conference information
        self.notification_center.post_notification("BlinkConferenceGotUpdate", sender=self, data=data)
        if self.notify_when_participants_changed:
            if self.previous_conference_users is not None and self.previous_conference_users != self.conference_info.users and len(self.conference_info.users) > 1:
                NSApp.delegate().contactsWindowController.speak_text('Conference participants changed')

        self.previous_conference_users = self.conference_info.users

    @objc.python_method
    def _NH_SIPConferenceDidAddParticipant(self, sender, data):
        self.log_info("Added participant to conference: %s" % data.participant)
        uri = sip_prefix_pattern.sub("", str(data.participant))
        try:
            contact = next((contact for contact in self.invited_participants if uri == contact.uri))
        except StopIteration:
            pass
        else:
            self.invited_participants.remove(contact)
            contact.destroy()
            # notify controllers who need conference information
            self.notification_center.post_notification("BlinkConferenceGotUpdate", sender=self)

    @objc.python_method
    def _NH_SIPConferenceDidNotAddParticipant(self, sender, data):
        self.log_info("Failed to add participant %s to conference: %s %s" % (data.participant, data.code, data.reason))
        uri = sip_prefix_pattern.sub("", str(data.participant))
        try:
            contact = next((contact for contact in self.invited_participants if uri == contact.uri))
        except StopIteration:
            self.log_info("Cannot find %s in the invited list" % uri)
        else:
            contact.detail = '%s (%s)' % (data.reason, data.code)
            self.failed_to_join_participants[uri]=time.time()
            self.log_info("Adding %s to failed list" % uri)
            if data.code >= 400 or data.code == 0:
                if data.code == 487:
                    contact.detail = NSLocalizedString("Nobody answered", "Contact detail")
                elif data.code == 408:
                    contact.detail = NSLocalizedString("Unreachable", "Contact detail")
                elif data.code == 486:
                    contact.detail = NSLocalizedString("Busy", "Contact detail")
                elif data.code == 603:
                    contact.detail = NSLocalizedString("Decline", "Contact detail")
                else:
                    reason = '%s (%s)' % (data.reason, data.code) if data.code else data.reason
                    contact.detail = NSLocalizedString("Invitation failed: %s", "Contact detail") % reason
            self.notification_center.post_notification("BlinkConferenceGotUpdate", sender=self)

    @objc.python_method
    def _NH_SIPConferenceGotAddParticipantProgress(self, sender, data):
        uri = sip_prefix_pattern.sub("", str(data.participant))
        try:
            contact = next((contact for contact in self.invited_participants if uri == contact.uri))
        except StopIteration:
            pass
        else:
            if data.code == 100:
                contact.detail = NSLocalizedString("Connecting...", "Contact detail")
            elif data.code in (180, 183):
                contact.detail = NSLocalizedString("Ringing...", "Contact detail")
            elif data.code == 200:
                contact.detail = NSLocalizedString("Invitation accepted", "Contact detail")
            elif data.code < 400:
                contact.detail = '%s (%s)' % (data.reason, data.code)

            # notify controllers who need conference information
            self.notification_center.post_notification("BlinkConferenceGotUpdate", sender=self)

    # Invitations through the room's video room (videoroom-invite): the server REFERs the focus for us and
    # reports each step with invite-status, shown on the invited participants as REFER outcomes are

    @objc.python_method
    def inviteThroughVideoroom(self, room, uris):
        """Invite uris (already in invited_participants) to the conference through its video room room."""
        uris = [sip_prefix_pattern.sub('', str(uri)) for uri in uris]
        if not uris:
            return
        if not hasattr(self, 'videoroom_invited'):
            self.videoroom_invited = set()      # invited through a video room, not REFERred
            self._invite_rooms = set()          # the video rooms whose invite-status we follow
        if room not in self._invite_rooms:
            self._invite_rooms.add(room)
            self.notification_center.add_observer(self, sender=room, name='VideoroomSessionGotInviteStatus')
            self.notification_center.add_observer(self, sender=room, name='VideoroomSessionDidChangeState')
        self.videoroom_invited.update(uris)
        self.log_info('Invite %s to conference through its video room' % ', '.join(uris))
        room.invite(uris)

    @objc.python_method
    def _NH_VideoroomSessionGotInviteStatus(self, sender, data):
        if data.uri not in getattr(self, 'videoroom_invited', ()):
            return
        if data.state == 'success':
            self._NH_SIPConferenceDidAddParticipant(sender, NotificationData(participant=data.uri))
        elif data.state == 'failed':
            self._NH_SIPConferenceDidNotAddParticipant(sender, NotificationData(participant=data.uri, code=data.code, reason=data.reason or 'failed'))
        else:
            self._NH_SIPConferenceGotAddParticipantProgress(sender, NotificationData(participant=data.uri, code=data.code or 100, reason=data.reason))

    @objc.python_method
    def _NH_VideoroomSessionDidChangeState(self, sender, data):
        if data.state == 'terminated' and sender in getattr(self, '_invite_rooms', ()):
            self._invite_rooms.discard(sender)
            self.notification_center.remove_observer(self, sender=sender, name='VideoroomSessionGotInviteStatus')
            self.notification_center.remove_observer(self, sender=sender, name='VideoroomSessionDidChangeState')

    @objc.python_method
    def _NH_SIPSessionTransferNewIncoming(self, sender, data):
        target = "%s@%s" % (data.transfer_destination.user.decode(), data.transfer_destination.host.decode())
        self.log_info('Incoming transfer request to %s' % target)
        self.notification_center.post_notification("BlinkSessionTransferNewIncoming", sender=self, data=data)
        if self.account.audio.auto_transfer:
            self.log_info('Auto-accepting transfer request')
            sender.accept_transfer()
        else:
            self.transfer_window = CallTransferWindowController(self, target)
            self.transfer_window.show()

    @objc.python_method
    def _NH_SIPSessionTransferNewOutgoing(self, sender, data):
        self.notification_center.post_notification("BlinkSessionTransferNewOutgoing", sender=self, data=data)

    @objc.python_method
    def _NH_SIPSessionTransferDidStart(self, sender, data):
        self.log_info('Transfer started')
        self.notification_center.post_notification("BlinkSessionTransferDidStart", sender=self, data=data)

    @objc.python_method
    def _NH_SIPSessionTransferDidEnd(self, sender, data):
        self.log_info('Transfer succeeded')
        self.notification_center.post_notification("BlinkSessionTransferDidEnd", sender=self, data=data)

    @objc.python_method
    def _NH_SIPSessionTransferDidFail(self, sender, data):
        self.log_info('Transfer failed %s: %s' % (data.code, data.reason))
        self.notification_center.post_notification("BlinkSessionTransferDidFail", sender=self, data=data)

    @objc.python_method
    def _NH_SIPSessionTransferGotProgress(self, sender, data):
        self.log_info('Transfer got progress %s: %s' % (data.code, data.reason))
        self.notification_center.post_notification("BlinkSessionTransferGotProgress", sender=self, data=data)

    @objc.python_method
    def _NH_BlinkChatWindowWasClosed(self, sender, data):
        self.startDeallocTimer()

    @objc.python_method
    def _NH_BlinkSessionDidFail(self, sender, data):
        self.startDeallocTimer()
        video_stream = self.streamHandlerOfType("video")
        if video_stream:
            video_stream.end()

    @objc.python_method
    def _NH_BlinkSessionDidEnd(self, sender, data):
        self.startDeallocTimer()

    @objc.python_method
    def _NH_BlinkTransportFailed(self, sender, data):
        if self.session is None:
            return

        if data.transport == self.transport:
            self.log_info("Connection lost to %s" % data.transport)

    @objc.python_method
    def _NH_AnsweringMachineRecordingDidEnd(self, sender, data):
        self.answering_machine_filename = data.filename


class CallTransferWindowController(NSObject):
    window = objc.IBOutlet()
    label = objc.IBOutlet()

    def __new__(cls, *args, **kwargs):
        return cls.alloc().init()

    def __init__(self, session_controller, target):
        NSBundle.loadNibNamed_owner_("CallTransferWindow", self)
        self.session_controller = session_controller
        self.label.setStringValue_(NSLocalizedString("Remote party would like to transfer you to %s\nWould you like to proceed and call this address?", "Label") % target)

    @objc.IBAction
    def callButtonClicked_(self, sender):
        self.session_controller._acceptTransfer()
        self.close()

    @objc.IBAction
    def cancelButtonClicked_(self, sender):
        self.session_controller._rejectTransfer()
        self.close()

    def show(self):
        self.window.makeKeyAndOrderFront_(None)

    def close(self):
        self.session_controller = None
        self.window.close()

