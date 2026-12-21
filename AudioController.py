# Copyright (C) 2009-2026 AG Projects. See LICENSE for details.
#

from AppKit import (NSAccessibilityChildrenAttribute,
                    NSAccessibilityDescriptionAttribute,
                    NSAccessibilityRoleDescriptionAttribute,
                    NSAccessibilityTitleAttribute,
                    NSAccessibilityUnignoredDescendant,
                    NSForegroundColorAttributeName,
                    NSFontAttributeName,
                    NSFontWeightRegular,
                    NSImageSymbolConfiguration,
                    NSMutableAttributedString,
                    NSTextAttachment,
                    NSApp,
                    NSOffState,
                    NSOnState,
                    NSCommandKeyMask,
                    NSEventTrackingRunLoopMode,
                    NSLeftMouseUp,
                    NSLineBreakByTruncatingTail,
                    NSSound)

from Foundation import (NSBundle,
                        NSColor,
                        NSDate,
                        NSEvent,
                        NSHeight,
                        NSImage,
                        NSMakeRange,
                        NSMaxX,
                        NSMenu,
                        NSMinX,
                        NSWidth,
                        NSRunLoop,
                        NSRunLoopCommonModes,
                        NSString,
                        NSAttributedString,
                        NSLocalizedString,
                        NSDictionary,
                        NSThread,
                        NSTimer,
                        NSZeroPoint,
                        NSURL,
                        NSWorkspace)
import objc

import datetime
import os
import string
import time
import uuid
import urllib.request, urllib.parse, urllib.error

from application.notification import IObserver, NotificationCenter, NotificationData
from application.python import Null
from collections import deque
from zope.interface import implementer
from util import sip_prefix_pattern, format_size, wait_for_thread

from sipsimple.account import BonjourAccount, AccountManager
from sipsimple.application import SIPApplication
from sipsimple.audio import WavePlayer
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.streams import MediaStreamRegistry
from sipsimple.threading import call_in_thread
from sipsimple.threading.green import run_in_green_thread
from sipsimple.util import ISOTimestamp

import AudioSession
from AnsweringMachine import AnsweringMachine
from BlinkLogger import BlinkLogger
from ContactListModel import BlinkPresenceContact
from HistoryManager import ChatHistory
from SessionInfoController import ice_candidates
from MediaStream import MediaStream, STREAM_IDLE, STREAM_PROPOSING, STREAM_INCOMING, STREAM_WAITING_DNS_LOOKUP, STREAM_FAILED, STREAM_RINGING, STREAM_DISCONNECTING, STREAM_CANCELLING, STREAM_CONNECTED, STREAM_CONNECTING
from MediaStream import STATE_CONNECTING, STATE_FAILED, STATE_DNS_FAILED, STATE_FINISHED
from ZRTPAuthentication import ZRTPAuthentication

from resources import Resources
from util import beautify_audio_codec, format_identity_to_string, normalize_sip_uri_for_outgoing_session, translate_alpha2digit, run_in_gui_thread


RecordingImages = []
def loadImages():
    if not RecordingImages:
        RecordingImages.append(NSImage.imageNamed_("recording1"))
        RecordingImages.append(NSImage.imageNamed_("recording2"))
        RecordingImages.append(NSImage.imageNamed_("recording3"))



STATISTICS_INTERVAL = 1.0
# Echo canceller statistics are sampled every N statistics ticks while the
# call is connected (see updateEchoCancellerStatistics).
EC_STATISTICS_INTERVAL = 10

# Minimum horizontal space kept between the audio status label and the
# session control buttons on the right side of the audio tile
AUDIO_STATUS_BUTTONS_GAP = 6

# For voice over IP over Ethernet, an RTP packet contains 54 bytes (or 432 bits) header. These 54 bytes consist of 14 bytes Ethernet header, 20 bytes IP header, 8 bytes UDP header and 12 bytes RTP header.
RTP_PACKET_OVERHEAD = 54


@implementer(IObserver)
class AudioController(MediaStream):

    type = "audio"

    view = objc.IBOutlet()
    label = objc.IBOutlet()
    elapsed = objc.IBOutlet()
    info = objc.IBOutlet()

    sessionInfoButton = objc.IBOutlet()
    audioStatus = objc.IBOutlet()
    srtpIcon = objc.IBOutlet()
    tlsIcon = objc.IBOutlet()
    segmentedButtons = objc.IBOutlet()
    segmentedConferenceButtons = objc.IBOutlet()

    transferMenu = objc.IBOutlet()
    sessionMenu = objc.IBOutlet()

    encryptionMenu = objc.IBOutlet()

    zrtp_show_verify_phrase = False # show verify phrase

    recordingImage = 0
    audioEndTime = None
    timer = None
    last_stats = None
    ec_stats_last = None
    ec_stats_counter = 0
    _ec_stats_unavailable_logged = False
    transfer_timer = None
    user_hanged_up = False
    transferred = False
    transfer_in_progress = False
    answeringMachine = None
    outbound_ringtone = None
    zrtp_controller = None

    holdByRemote = False
    holdByLocal = False
    mutedInConference = False
    transferEnabled = False
    duration = 0
    show_zrtp_ok_status_countdown = 0

    recording_path = None

    status = STREAM_IDLE
    hangup_reason = None
    ending_session = False     # hangup pressed: the whole session ends, not only its audio
    early_media = False
    audio_has_quality_issues = False
    previous_rx_bytes = 0
    previous_tx_bytes = 0
    previous_tx_packets = 0
    previous_rx_packets = 0

    encryption_segment = 0
    transfer_segment   = 1
    hold_segment       = 2
    record_segment     = 3
    hangup_segment     = 4
    normal_segments    = (encryption_segment, transfer_segment, hold_segment, record_segment, hangup_segment)

    conference_mute_segment   = 0
    conference_hold_segment   = 1
    conference_record_segment = 2
    conference_hangup_segment = 3
    conference_segments  = (conference_mute_segment, conference_hold_segment, conference_record_segment, conference_hangup_segment)
    timestamp = time.time()

    @objc.python_method
    @classmethod
    def createStream(self, stereo=False):
        # a stereo call (StereoCalls.py): it offers only the codecs that carry stereo (Opus)
        return MediaStreamRegistry.AudioStream(stereo=True) if stereo else MediaStreamRegistry.AudioStream()

    @objc.python_method
    def resetStream(self):
        self.sessionController.log_debug("Reset stream %s" % self)
        self.notification_center.discard_observer(self, sender=self.stream)
        stereo = getattr(self.stream, 'stereo', None)       # a stereo call stays one
        self.stream = MediaStreamRegistry.AudioStream(stereo=True) if stereo else MediaStreamRegistry.AudioStream()
        self.notification_center.add_observer(self, sender=self.stream)
        self.previous_rx_bytes = 0
        self.previous_tx_bytes = 0
        self.timestamp = time.time()
        self.show_zrtp_ok_status_countdown = 0

    @property
    def zrtp_sas(self):
        if not self.zrtp_active:
            return None
        return self.stream.encryption.zrtp.sas

    @property
    def zrtp_verified(self):
        if not self.zrtp_active:
            return False
        return self.stream.encryption.zrtp.verified

    @property
    def zrtp_active(self):
        return self.stream.encryption.type == 'ZRTP' and self.stream.encryption.active

    @property
    def encryption_active(self):
        return self.stream.encryption.active

    @property
    def srtp_active(self):
        return self.stream.encryption.type == 'SRTP/SDES' and self.stream.encryption.active

    @objc.python_method
    def reset(self):
        self.early_media = False
        objc.super(AudioController, self).reset()

    def initWithOwner_stream_(self, scontroller, stream):
        self = objc.super(AudioController, self).initWithOwner_stream_(scontroller, stream)
        scontroller.log_debug("Creating %s" % self)

        self.statistics = {'loss_rx': 0, 'loss_tx': 0, 'rtt':0 , 'jitter':0 , 'rx_bytes': 0, 'tx_bytes': 0}
        # 5 minutes of history data for Session Info graphs
        self.loss_rx_history = deque(maxlen=300)
        self.loss_tx_history = deque(maxlen=300)
        self.rtt_history = deque(maxlen=300)
        self.jitter_history = deque(maxlen=300)
        self.rx_speed_history = deque(maxlen=300)
        self.tx_speed_history = deque(maxlen=300)

        self.notification_center = NotificationCenter()
        self.notification_center.add_observer(self, sender=self.sessionController)

        self.ice_negotiation_status = NSLocalizedString("Disabled", "Label") if not self.sessionController.account.nat_traversal.use_ice else None

        NSBundle.loadNibNamed_owner_("AudioSession", self)

        self.contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(self.sessionController.target_uri, exact_match=True)

        self.label.setTextColor_(NSColor.labelColor())
        self.audioStatus.cell().setLineBreakMode_(NSLineBreakByTruncatingTail)

        item = self.view.menu().itemWithTag_(20) # add to contacts
        item.setEnabled_(not self.contact)
        item.setTitle_(NSLocalizedString("Add %s to Contacts", "Audio contextual menu") % self.sessionController.displayTitleShort)

        _label = format_identity_to_string(self.sessionController.remoteIdentity)
        self.view.accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Session to %s", "Accesibility outlet description") % _label, NSAccessibilityTitleAttribute)

        segmentChildren = NSAccessibilityUnignoredDescendant(self.segmentedButtons).accessibilityAttributeValue_(NSAccessibilityChildrenAttribute);
        segmentChildren.objectAtIndex_(0).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Transfer Call", "Accesibility outlet description"), NSAccessibilityDescriptionAttribute)
        segmentChildren.objectAtIndex_(1).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Hold Call", "Accesibility outlet description"), NSAccessibilityDescriptionAttribute)
        segmentChildren.objectAtIndex_(2).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Record Audio", "Accesibility outlet description"), NSAccessibilityDescriptionAttribute)
        segmentChildren.objectAtIndex_(3).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Hangup Call", "Accesibility outlet description"), NSAccessibilityDescriptionAttribute)
        segmentChildren.objectAtIndex_(0).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Push button", "Accesibility outlet description"), NSAccessibilityRoleDescriptionAttribute)
        segmentChildren.objectAtIndex_(1).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Push button", "Accesibility outlet description"), NSAccessibilityRoleDescriptionAttribute)
        segmentChildren.objectAtIndex_(2).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Push button", "Accesibility outlet description"), NSAccessibilityRoleDescriptionAttribute)
        segmentChildren.objectAtIndex_(3).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Push button", "Accesibility outlet description"), NSAccessibilityRoleDescriptionAttribute)

        segmentChildren = NSAccessibilityUnignoredDescendant(self.segmentedConferenceButtons).accessibilityAttributeValue_(NSAccessibilityChildrenAttribute);
        segmentChildren.objectAtIndex_(0).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Mute Participant", "Accesibility outlet description"), NSAccessibilityDescriptionAttribute)
        segmentChildren.objectAtIndex_(1).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Hold Call", "Accesibility outlet description"), NSAccessibilityDescriptionAttribute)
        segmentChildren.objectAtIndex_(2).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Record Audio", "Accesibility outlet description"), NSAccessibilityDescriptionAttribute)
        segmentChildren.objectAtIndex_(3).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Hangup Call", "Accesibility outlet description"), NSAccessibilityDescriptionAttribute)
        segmentChildren.objectAtIndex_(0).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Push button", "Accesibility outlet description"), NSAccessibilityRoleDescriptionAttribute)
        segmentChildren.objectAtIndex_(1).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Push button", "Accesibility outlet description"), NSAccessibilityRoleDescriptionAttribute)
        segmentChildren.objectAtIndex_(2).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Push button", "Accesibility outlet description"), NSAccessibilityRoleDescriptionAttribute)
        segmentChildren.objectAtIndex_(3).accessibilitySetOverrideValue_forAttribute_(NSLocalizedString("Push button", "Accesibility outlet description"), NSAccessibilityRoleDescriptionAttribute)

        self.elapsed.setStringValue_("")
        self.info.setStringValue_("")
        self.view.setDelegate_(self)

        if not self.timer:
            self.timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(1.0, self, "updateTimer:", None, True)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSRunLoopCommonModes)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSEventTrackingRunLoopMode)

        loadImages()

        self.transferEnabled = NSApp.delegate().call_transfer_enabled
        self.recordingEnabled = NSApp.delegate().answering_machine_enabled

        self.setSegmentedButtons("normal")
        self.sessionInfoButton.setEnabled_(True)
        return self

    @objc.python_method
    def setSegmentedButtons(self, type):
        if type == 'normal':
            self.segmentedButtons.setHidden_(False)
            self.segmentedConferenceButtons.setHidden_(True)
        elif type == 'conference':
            self.segmentedButtons.setHidden_(True)
            self.segmentedConferenceButtons.setHidden_(False)

    @objc.python_method
    def invalidateTimers(self):
        if self.transfer_timer is not None and self.transfer_timer.isValid():
            self.transfer_timer.invalidate()
        self.transfer_timer = None

    def dealloc(self):
        self.notification_center = None
        self.stream = None
        if self.timer is not None and self.timer.isValid():
            self.timer.invalidate()
        self.timer = None
        self.hangup_reason = None
        self.ending_session = False
        self.view.removeFromSuperview()
        self.view.release()
        self.sessionController.log_debug("Dealloc %s" % self)
        self.sessionController = None
        objc.super(AudioController, self).dealloc()

    @objc.python_method
    def startIncoming(self, is_update, is_answering_machine=False, add_to_conference=False):
        self.sessionController.log_info("Start incoming %s" % self)
        self.notification_center.add_observer(self, sender=self.stream)
        self.notification_center.add_observer(self, sender=self.sessionController)

        if is_answering_machine:
            self.sessionController.accounting_for_answering_machine = True
            self.sessionController.log_info("Session handled by answering machine")

            self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("audio"), self.transfer_segment)
            self.segmentedButtons.setEnabled_forSegment_(False, self.hold_segment)
            self.segmentedButtons.setEnabled_forSegment_(False, self.record_segment)
            self.segmentedButtons.cell().setToolTip_forSegment_(NSLocalizedString("Take over the call", "Audio call tooltip"), self.transfer_segment)

            self.answeringMachine = AnsweringMachine(self.sessionController.session, self.stream)
            self.answeringMachine.start()

        self.updateSessionLabel(self.sessionController.displayTitleShort)
        self.label.setToolTip_(self.sessionController.remoteAOR)
        self.updateTLSIcon()
        NSApp.delegate().contactsWindowController.showAudioSession(self, add_to_conference=add_to_conference)
        self.changeStatus(STREAM_PROPOSING if is_update else STREAM_INCOMING)

    @objc.python_method
    def startOutgoing(self, is_update):
        self.sessionController.log_info("Start outgoing audio session...")
        self.notification_center.add_observer(self, sender=self.stream)
        self.notification_center.add_observer(self, sender=self.sessionController)
        self.updateSessionLabel(self.sessionController.displayTitleShort)
        self.label.setToolTip_(self.sessionController.remoteAOR)
        NSApp.delegate().contactsWindowController.showAudioSession(self)
        self.changeStatus(STREAM_PROPOSING if is_update else STREAM_WAITING_DNS_LOOKUP)

    @objc.python_method
    def sessionStateChanged(self, state, detail):
        if state == STATE_CONNECTING:
            self.updateTLSIcon()
            self.changeStatus(STREAM_CONNECTING)
        if state in (STATE_FAILED, STATE_DNS_FAILED):
            self.audioEndTime = time.time()
            if detail.startswith("DNS Lookup"):
                self.changeStatus(STREAM_FAILED, NSLocalizedString("DNS Lookup failed", "Audio status label"))
            else:
                self.changeStatus(STREAM_FAILED, detail)
        elif state == STATE_FINISHED:
            self.audioEndTime = time.time()
            self.changeStatus(STREAM_IDLE, detail)

    @objc.python_method
    def end(self):
        #self.sessionController.log_info("End %s in state %s" % (self, self.status))
        status = self.status
        if status in [STREAM_FAILED]:
            self.audioEndTime = time.time()
            self.changeStatus(STREAM_DISCONNECTING)
        elif status in [STREAM_IDLE]:
            self.audioEndTime = time.time()
            self.changeStatus(STREAM_DISCONNECTING)
        elif status == STREAM_PROPOSING:
            self.sessionController.cancelProposal(self)
            self.changeStatus(STREAM_CANCELLING)
        elif status == STREAM_WAITING_DNS_LOOKUP:
            self.sessionController.endStream(self)
            self.audioEndTime = time.time()
            self.changeStatus(STREAM_IDLE)
        else:
            self.sessionController.endStream(self)
            self.audioEndTime = time.time()
            self.changeStatus(STREAM_DISCONNECTING)

    @property
    def isActive(self):
        if self.view:
            return self.view.selected
        return False

    @property
    def isConferencing(self):
        return self.view.conferencing

    @property
    def canConference(self):
        return self.status not in (STREAM_FAILED, STREAM_IDLE, STREAM_DISCONNECTING)

    @property
    def canTransfer(self):
        return self.status in (STREAM_CONNECTED)

    @objc.python_method
    def answerCall(self):
        self.sessionController.log_info("Taking over call on answering machine...")

        self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("transfer"), self.transfer_segment)
        self.segmentedButtons.cell().setToolTip_forSegment_(NSLocalizedString("Call transfer", "Audio call tooltip"), self.transfer_segment)
        self.segmentedButtons.setEnabled_forSegment_(self.transferEnabled, self.transfer_segment)

        self.segmentedButtons.cell().setToolTip_forSegment_(NSLocalizedString("Put the call on hold", "Audio call tooltip"), self.hold_segment)
        self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("pause"), self.hold_segment)

        self.segmentedButtons.setEnabled_forSegment_(self.recordingEnabled, self.record_segment)
        self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("record"), self.record_segment)

        self.updateAudioStatusWithCodecInformation()
        self.answeringMachine.stop()
        self.sessionController.accounting_for_answering_machine = False
        self.answeringMachine = None

    @objc.python_method
    def hold(self):
        if self.session and not self.holdByLocal and self.status not in (STREAM_IDLE, STREAM_FAILED):
            self.stream.device.output_muted = True
            if not self.answeringMachine:
                self.session.hold()
            self.holdByLocal = True
            self.changeStatus(self.status)
            self.notification_center.post_notification("BlinkAudioStreamChangedHoldState", sender=self)

    @objc.python_method
    def unhold(self):
        if self.session and self.holdByLocal and self.status not in (STREAM_IDLE, STREAM_FAILED):
            self.stream.device.output_muted = False
            if not self.answeringMachine:
                self.session.unhold()
            self.holdByLocal = False
            self.changeStatus(self.status)
            self.notification_center.post_notification("BlinkAudioStreamChangedHoldState", sender=self)

    @objc.python_method
    def sessionBoxKeyPressEvent(self, sender, event):
        s = event.characters()
        if s and self.stream:
            key = s[0]
            if event.modifierFlags() & NSCommandKeyMask:
                if key == 'i':
                    if self.sessionController.info_panel is not None:
                        self.sessionController.info_panel.toggle()
            else:
                key = key.upper()
                if key == " ":
                    if not self.isConferencing:
                        self.toggleHold()
                elif key == chr(27):
                    if not self.isConferencing:
                        self.end()
                elif key in string.digits+string.ascii_uppercase+'#*':
                    self.send_dtmf(key)

    @objc.python_method
    def send_dtmf(self, key):
        if not self.stream:
            return

        key = translate_alpha2digit(key)

        try:
            self.stream.send_dtmf(key)
        except RuntimeError:
            pass
        else:
            self.sessionController.log_info("Sent DTMF code %s" % key)
            filename = 'dtmf_%s_tone.wav' % {'*': 'star', '#': 'pound'}.get(key, key)
            wave_player = WavePlayer(SIPApplication.voice_audio_mixer, Resources.get(filename))
            if self.session.account.rtp.inband_dtmf:
                self.stream.bridge.add(wave_player)
            SIPApplication.voice_audio_bridge.add(wave_player)
            wave_player.start()

    @objc.python_method
    def sessionBoxDidActivate(self, sender):
        if self.isConferencing:
            NSApp.delegate().contactsWindowController.unholdConference()
            self.updateLabelColor()
        elif self.answeringMachine:
            self.answeringMachine.unmute_output()
        else:
            NSApp.delegate().contactsWindowController.holdConference()
            self.unhold()

        self.notification_center.post_notification("ActiveAudioSessionChanged", sender=self)

        # Clicking a call says which conversation the user is in. If the
        # messages pane is already open it follows the call; it is never opened
        # by this.
        try:
            NSApp.delegate().contactsWindowController.switchMessagePaneToSession(self.sessionController)
        except Exception:
            pass

    @objc.python_method
    def sessionBoxDidDeactivate(self, sender):
        if self.isConferencing:
            if not sender.conferencing: # only hold if the sender is a non-conference session
                NSApp.delegate().contactsWindowController.holdConference()
            self.updateLabelColor()
        elif self.answeringMachine:
            self.answeringMachine.mute_output()
        else:
            self.hold()

    @objc.python_method
    def sessionBoxDidAddConferencePeer(self, sender, peer):
        if self == peer:
            return

        if type(peer) == str:
            self.sessionController.log_info("New session and conference of %s to contact %s initiated through drag&drop" % (self.sessionController.titleLong,
                  peer))
            # start Audio call to peer and add it to conference
            self.view.setConferencing_(True)
            session = NSApp.delegate().contactsWindowController.startSessionWithTarget(peer)
            if session:
                peer = session.streamHandlerOfType("audio")
                peer.view.setConferencing_(True)
                self.addToConference()
                peer.addToConference()
            else:
                self.view.setConferencing_(False)

            return False
        else:
            self.sessionController.log_info("Conference of %s with %s initiated through drag&drop" % (self.sessionController.titleLong,
                  peer.sessionController.titleLong))
            # if conference already exists and neither self nor peer are part of it:
            #     return False
            # else conference the sessions

            # set both as under conference before actually adding to avoid getting the session
            # that gets added to the conference last getting held by the 1st
            self.view.setConferencing_(True)
            peer.view.setConferencing_(True)

            self.addToConference()
            peer.addToConference()
            return True

    @objc.python_method
    def sessionBoxDidRemoveFromConference(self, sender):
        self.sessionController.log_info("Removed %s from conference through drag&drop" % self.sessionController.titleLong)
        self.removeFromConference()

    @objc.python_method
    def addToConference(self):
        if self.holdByLocal:
            self.unhold()
        self.mutedInConference = False
        NSApp.delegate().contactsWindowController.addAudioSessionToConference(self)
        self.setSegmentedButtons("conference")
        self.view.setConferencing_(True)
        self.updateLabelColor()

    @objc.python_method
    def removeFromConference(self):
        NSApp.delegate().contactsWindowController.removeAudioSessionFromConference(self)
        self.setSegmentedButtons("normal")

        if not self.isActive:
            self.hold()
        if self.mutedInConference:
            self.stream.muted = False
            self.mutedInConference = False
            self.segmentedConferenceButtons.setImage_forSegment_(NSImage.imageNamed_("mute"), self.conference_mute_segment)
        self.updateLabelColor()

    @objc.python_method
    def toggleHold(self):
        if self.session:
            if self.holdByLocal:
                self.unhold()
                self.view.setSelected_(True)
            else:
                self.hold()

    @objc.python_method
    def transferSession(self, target):
        self.sessionController.transferSession(target)

    def updateTimer_(self, timer):
        self.updateStatistics()
        self.updateTileStatistics()
        settings = SIPSimpleSettings()

        if self.status == STREAM_CONNECTED and self.answeringMachine:
            duration = self.answeringMachine.duration

            if duration and duration >= settings.answering_machine.max_recording_duration:
                self.sessionController.log_info("Answering machine recording time limit reached, hanging up...")
                self.end()
                return

        if self.status in [STREAM_IDLE, STREAM_FAILED, STREAM_DISCONNECTING, STREAM_CANCELLING] or self.user_hanged_up:
            if not self.sessionController.try_next_hop or self.user_hanged_up:
                if self.audioEndTime and (time.time() - self.audioEndTime > settings.gui.close_delay):
                    # clear first: an exception below must not make the timer retry this every second
                    self.audioEndTime = None
                    if timer.isValid():
                        timer.invalidate()
                    try:
                        self.removeFromSession()
                    except Exception as e:
                        self.sessionController.log_error("Cannot remove the audio stream handler: %s" % e)
                    try:
                        NSApp.delegate().contactsWindowController.finalizeAudioSession(self)
                    except Exception as e:
                        import traceback
                        self.sessionController.log_error("Cannot finalize the audio session: %s\n%s" % (e, traceback.format_exc()))
                    return

        if self.stream and self.stream.recorder is not None and self.stream.recorder.is_active:
            if self.isConferencing:
                self.segmentedConferenceButtons.setImage_forSegment_(RecordingImages[self.recordingImage], self.conference_record_segment)
            else:
                self.segmentedButtons.setImage_forSegment_(RecordingImages[self.recordingImage], self.record_segment)

            self.recordingImage += 1
            if self.recordingImage >= len(RecordingImages):
                self.recordingImage = 0

        if self.stream and self.stream.codec and self.stream.sample_rate:
            try:
                if self.sessionController.outbound_audio_calls < 3 and self.duration < 3 and self.sessionController.account is not BonjourAccount() and self.sessionController.session.direction == 'outgoing' and self.sessionController.remoteIdentity.user.isdigit():
                    self.audioStatus.setTextColor_(NSColor.orangeColor())
                    self.audioStatus.setStringValue_(NSLocalizedString("Enter DTMF using keyboard", "Audio status label"))
                    self.sizeAudioStatusToFit()
                else:
                    if not self.hangup_reason:
                        self.updateAudioStatusWithCodecInformation()
            except AttributeError:
                # TODO: self.sessionController.remoteIdentity is sometimes an URI sometimes a To/From header...
                pass

    def transferFailed_(self, timer):
        self.changeStatus(STREAM_CONNECTED)

    @objc.python_method
    def updateSessionLabel(self, text):
        #formattedText = NSAttributedString.alloc().initWithString_attributes_(NSLocalizedString(text, "audio_status_Label"), NSDictionary.dictionaryWithObject_forKey_(NSColor.labelColor(), NSForegroundColorAttributeName))
        self.label.setStringValue_(text)
        
    @objc.python_method
    def sizeAudioStatusToFit(self):
        """Fit the status label to its text without running under the session control buttons"""
        frame = self.audioStatus.frame()
        origin_x = NSMinX(frame)

        self.audioStatus.sizeToFit()
        frame = self.audioStatus.frame()
        frame.origin.x = origin_x

        limit = None
        for buttons in (self.segmentedButtons, self.segmentedConferenceButtons):
            if buttons is None or buttons.isHidden():
                continue
            edge = NSMinX(buttons.frame())
            limit = edge if limit is None else min(limit, edge)

        if limit is None:
            limit = NSMaxX(self.view.bounds())

        available = limit - AUDIO_STATUS_BUTTONS_GAP - origin_x
        if available < 0:
            available = 0

        if NSWidth(frame) > available:
            frame.size.width = available

        self.audioStatus.setFrame_(frame)

    @objc.python_method
    def updateAudioStatusWithSessionState(self, text, error=False):
        if not error and self.zrtp_show_verify_phrase:
            return

        if error:
            self.audioStatus.setTextColor_(NSColor.redColor())
        else:
            self.audioStatus.setTextColor_(NSColor.labelColor())
            
        formattedText = NSAttributedString.alloc().initWithString_attributes_(NSLocalizedString(text, "audio_status_Label"), NSDictionary.dictionaryWithObject_forKey_(NSColor.orangeColor(), NSForegroundColorAttributeName))

        self.audioStatus.setStringValue_(formattedText)
        self.sizeAudioStatusToFit()
        self.audioStatus.display()

    @objc.python_method
    def setAudioStatusWithStereoSymbol(self, text):
        """The codec status, with the stereo symbol after it in a stereo call (StereoCalls.py)."""
        from StereoCalls import stereo_received
        stereo = stereo_received(self.stream)
        self.audioStatus.setToolTip_(NSLocalizedString("Stereo call (Opus stereo, no echo cancellation)", "Tooltip") if stereo else None)
        image = NSImage.imageWithSystemSymbolName_accessibilityDescription_('hifispeaker.2', NSLocalizedString("Stereo", "Label")) if stereo else None
        if image is None:
            self.audioStatus.setStringValue_(text)
            return
        font = self.audioStatus.font()
        color = self.audioStatus.textColor()
        configuration = NSImageSymbolConfiguration.configurationWithPointSize_weight_(font.pointSize(), NSFontWeightRegular)
        attachment = NSTextAttachment.alloc().init()
        attachment.setImage_(image.imageWithSymbolConfiguration_(configuration) or image)
        attributes = {NSFontAttributeName: font, NSForegroundColorAttributeName: color}
        status = NSMutableAttributedString.alloc().initWithString_attributes_(text + " ", attributes)
        symbol = NSMutableAttributedString.attributedStringWithAttachment_(attachment).mutableCopy()
        symbol.addAttribute_value_range_(NSForegroundColorAttributeName, color, NSMakeRange(0, symbol.length()))
        status.appendAttributedString_(symbol)
        self.audioStatus.setAttributedStringValue_(status)

    @objc.python_method
    def updateAudioStatusWithCodecInformation(self):
        if self.zrtp_show_verify_phrase:
            return

        if self.show_zrtp_ok_status_countdown > 0:
            self.audioStatus.setTextColor_(NSColor.colorWithDeviceRed_green_blue_alpha_(53/256.0, 100/256.0, 204/256.0, 1.0))
            self.audioStatus.setStringValue_(NSLocalizedString("Encrypted using ZRTP", "Audio status label"))
            self.show_zrtp_ok_status_countdown -= 1
            self.sizeAudioStatusToFit()
            return
        
        if self.transfer_in_progress or self.transferred:
            return
        if self.holdByLocal and not self.answeringMachine:
            self.audioStatus.setTextColor_(NSColor.colorWithDeviceRed_green_blue_alpha_(53/256.0, 100/256.0, 204/256.0, 1.0))
            self.audioStatus.setStringValue_(NSLocalizedString("On Hold", "Audio status label"))
        elif self.holdByRemote and not self.answeringMachine:
            self.audioStatus.setTextColor_(NSColor.colorWithDeviceRed_green_blue_alpha_(53/256.0, 100/256.0, 204/256.0, 1.0))
            self.audioStatus.setStringValue_(NSLocalizedString("Hold by Remote", "Audio status label"))
        else:
            if self.answeringMachine:
                self.audioStatus.setStringValue_(NSLocalizedString("Answering machine active", "Audio status label"))
            elif self.stream.sample_rate and self.stream.codec:
                sample_rate = self.stream.sample_rate/1000
                codec = beautify_audio_codec(self.stream.codec)

                if self.stream.sample_rate and self.stream.sample_rate >= 16000:
                    self.audioStatus.setTextColor_(NSColor.colorWithDeviceRed_green_blue_alpha_(53/256.0, 100/256.0, 204/256.0, 1.0))
                    hd_label = NSLocalizedString("Wideband", "Label")
                else:
                    self.audioStatus.setTextColor_(NSColor.labelColor())
                    hd_label = NSLocalizedString("Narrowband", "Label")
                #self.audioStatus.setStringValue_(u"%s (%s %0.fkHz)" % (hd_label, codec, sample_rate))
                self.setAudioStatusWithStereoSymbol("%s (%s)" % (hd_label, codec))

        self.sizeAudioStatusToFit()

    @objc.python_method
    def updateLabelColor(self):
        return
        if self.isConferencing:
            if self.view.selected:
                self.label.setTextColor_(NSColor.selectedContentBackgroundColor())
            else:
                self.label.setTextColor_(NSColor.labelColor())
        else:
            if self.holdByLocal or self.holdByRemote:
                self.label.setTextColor_(NSColor.selectedContentBackgroundColor())
            else:
                self.label.setTextColor_(NSColor.labelColor())

    @objc.python_method
    def updateTLSIcon(self):
        if self.session and self.session.transport == "tls":
            frame = self.label.frame()
            frame.origin.x = NSMaxX(self.tlsIcon.frame())
            self.label.setFrame_(frame)
            
            self.tlsIcon.setHidden_(False)
        else:
            frame = self.label.frame()
            frame.origin.x = NSMinX(self.tlsIcon.frame())
            self.label.setFrame_(frame)
            self.tlsIcon.setHidden_(True)

    @objc.python_method
    def changeStatus(self, new_status, fail_reason=None):
        self.sessionController.log_debug('changeStatus %s from %s to %s' % (self, self.status, new_status))
        if not NSThread.isMainThread():
            raise Exception("called from non-main thread")

        oldstatus = self.status

        if self.status == new_status:
            return

        self.status = new_status
        status = self.status

        if status in (STREAM_DISCONNECTING, STREAM_IDLE, STREAM_FAILED) and self.ec_stats_last is not None:
            self.sessionController.log_info("Echo canceller at end of call: %s" % (self.ec_stats_last.get('info') or self.ec_stats_last))
            self.notification_center.post_notification("BlinkAudioEchoCancellerStatistics", sender=self,
                                                       data=NotificationData(statistics=self.ec_stats_last, final=True))
            self.ec_stats_last = None
            self.ec_stats_counter = 0

        if status == STREAM_WAITING_DNS_LOOKUP:
            self.updateAudioStatusWithSessionState(NSLocalizedString("Finding Destination...", "Audio status label"))
        elif status == STREAM_RINGING:
            self.updateAudioStatusWithSessionState(NSLocalizedString("Ringing...", "Audio status label"))
        elif status == STREAM_CONNECTING:
            self.updateTLSIcon()
            self.updateAudioStatusWithSessionState(NSLocalizedString("Connecting...", "Audio status label"))
        elif status == STREAM_PROPOSING:
            self.updateTLSIcon()
            self.updateAudioStatusWithSessionState(NSLocalizedString("Adding Audio...", "Audio status label"))
        elif status == STREAM_CONNECTED:
            if not self.answeringMachine:
                if self.holdByLocal:
                    self.segmentedButtons.setSelected_forSegment_(True, self.hold_segment)
                    self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("paused"), self.hold_segment)

                    self.segmentedConferenceButtons.setSelected_forSegment_(True, self.conference_hold_segment)
                    self.segmentedConferenceButtons.setImage_forSegment_(NSImage.imageNamed_("paused"), self.conference_hold_segment)
                else:
                    self.segmentedButtons.setSelected_forSegment_(False, self.hold_segment)
                    self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("pause"), self.hold_segment)

                    self.segmentedConferenceButtons.setSelected_forSegment_(False, self.conference_hold_segment)
                    self.segmentedConferenceButtons.setImage_forSegment_(NSImage.imageNamed_("pause"), self.conference_hold_segment)
            else:
                self.segmentedButtons.setSelected_forSegment_(self.recordingEnabled, self.record_segment)
                self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("recording1"), self.record_segment)

            self.updateAudioStatusWithCodecInformation()
            self.updateLabelColor()
            self.updateTLSIcon()
            self.update_encryption_icon()

            NSApp.delegate().contactsWindowController.updateAudioButtons()
        elif status == STREAM_DISCONNECTING:
            if len(self.sessionController.streamHandlers) > 1 and not self.ending_session:
                self.hangup_reason = NSLocalizedString("Audio Removed", "Audio status label")
                self.updateAudioStatusWithSessionState(NSLocalizedString("Audio Removed", "Audio status label"))
            elif oldstatus == STREAM_WAITING_DNS_LOOKUP:
                self.updateAudioStatusWithSessionState(NSLocalizedString("Session Cancelled", "Audio status label"))
            else:
                self.hangup_reason = NSLocalizedString("Session Ended", "Audio status label")
                self.updateAudioStatusWithSessionState(NSLocalizedString("Session Ended", "Audio status label"))
        elif status == STREAM_CANCELLING:
            self.updateAudioStatusWithSessionState(NSLocalizedString("Cancelling Request...", "Audio status label"))
        elif status == STREAM_INCOMING:
            self.updateTLSIcon()
            self.updateAudioStatusWithSessionState(NSLocalizedString("Accepting Session...", "Audio status label"))
        elif status == STREAM_IDLE:
            if self.user_hanged_up:
                self.updateAudioStatusWithSessionState(NSLocalizedString("Session Ended", "Audio status label"))
            elif oldstatus in (STREAM_CONNECTING, STREAM_PROPOSING, STREAM_WAITING_DNS_LOOKUP, STREAM_IDLE):
                self.updateAudioStatusWithSessionState(NSLocalizedString("Session Cancelled", "Audio status label"))
            elif not self.transferred:
                if fail_reason == "remote":
                    self.updateAudioStatusWithSessionState(NSLocalizedString("Session Ended by Remote", "Audio status label"))
                elif fail_reason == "local":
                    status = self.hangup_reason if self.hangup_reason else NSLocalizedString("Session Ended", "Audio status label")
                    self.updateAudioStatusWithSessionState(status)
                else:
                    self.updateAudioStatusWithSessionState(NSLocalizedString("Session Cancelled", "Audio status label"))
            self.sizeAudioStatusToFit()

        elif status == STREAM_FAILED:
            self.audioEndTime = time.time()
            if self.user_hanged_up and oldstatus in (STREAM_CONNECTING, STREAM_PROPOSING):
                self.updateAudioStatusWithSessionState(NSLocalizedString("Session Cancelled", "Audio status label"))
            elif oldstatus == STREAM_CANCELLING:
                self.updateAudioStatusWithSessionState(NSLocalizedString("Request Cancelled", "Audio status label"), True)
            elif oldstatus != STREAM_FAILED:
                self.updateAudioStatusWithSessionState(fail_reason[0:32].title() if fail_reason else NSLocalizedString("Error", "Audio status label"), True)

        if status == STREAM_CONNECTED:
            self.segmentedButtons.setEnabled_forSegment_(True, self.encryption_segment)
            self.segmentedButtons.setEnabled_forSegment_(self.transferEnabled, self.transfer_segment)
            self.segmentedButtons.setEnabled_forSegment_(True, self.hold_segment)
            self.segmentedButtons.setEnabled_forSegment_(self.recordingEnabled, self.record_segment)
            self.segmentedButtons.setEnabled_forSegment_(True, self.hangup_segment)

            self.segmentedConferenceButtons.setEnabled_forSegment_(True, self.conference_mute_segment)
            self.segmentedConferenceButtons.setEnabled_forSegment_(True, self.conference_hold_segment)
            self.segmentedConferenceButtons.setEnabled_forSegment_(self.recordingEnabled, self.conference_record_segment)
            self.segmentedConferenceButtons.setEnabled_forSegment_(True, self.conference_hangup_segment)

        elif status in (STREAM_CONNECTING, STREAM_PROPOSING, STREAM_INCOMING, STREAM_WAITING_DNS_LOOKUP, STREAM_RINGING):
            for i in range(len(self.normal_segments)):
                self.segmentedButtons.setEnabled_forSegment_(False, i)
            self.segmentedButtons.setEnabled_forSegment_(True, self.hangup_segment)

            for i in range(len(self.conference_segments)):
                self.segmentedConferenceButtons.setEnabled_forSegment_(False, i)
            self.segmentedConferenceButtons.setEnabled_forSegment_(True, self.conference_hangup_segment)

        elif status == STREAM_FAILED:
            for i in range(len(self.normal_segments)):
                self.segmentedButtons.setEnabled_forSegment_(False, i)
            for i in range(len(self.conference_segments)):
                self.segmentedConferenceButtons.setEnabled_forSegment_(False, i)
        else:
            for i in range(len(self.normal_segments)):
                self.segmentedButtons.setEnabled_forSegment_(False, i)

            for i in range(len(self.conference_segments)):
                self.segmentedConferenceButtons.setEnabled_forSegment_(False, i)

        if status in (STREAM_IDLE, STREAM_FAILED):
            self.view.setDelegate_(None)

        MediaStream.changeStatus(self, oldstatus, new_status, fail_reason)

    @objc.python_method
    def updateStatistics(self):
        if not self.stream:
            return

        stats = self.stream.statistics
        if stats is not None and self.last_stats is not None:
            jitter = stats['rx']['jitter']['last'] / 1000.0 + stats['tx']['jitter']['last'] / 1000.0
            rtt = stats['rtt']['last'] / 1000 / 2

            rx_packets = stats['rx']['packets'] - self.last_stats['rx']['packets']
            rx_lost_packets = stats['rx']['packets_lost'] - self.last_stats['rx']['packets_lost']
            loss_rx = 100.0 * rx_lost_packets / rx_packets if rx_packets else 0

            tx_packets = stats['tx']['packets'] - self.last_stats['tx']['packets']
            tx_lost_packets = stats['tx']['packets_lost'] - self.last_stats['tx']['packets_lost']
            loss_tx = 100.0 * tx_lost_packets / tx_packets if tx_packets else 0

            self.statistics['loss_rx'] = loss_rx
            self.statistics['loss_tx'] = loss_tx
            self.statistics['jitter'] = jitter
            self.statistics['rtt'] = rtt

            rx_overhead = (stats['rx']['packets'] - self.previous_rx_packets) * RTP_PACKET_OVERHEAD
            tx_overhead = (stats['tx']['packets'] - self.previous_tx_packets) * RTP_PACKET_OVERHEAD

            if self.previous_rx_packets:
                self.statistics['rx_bytes'] = stats['rx']['bytes']/STATISTICS_INTERVAL - self.previous_rx_bytes + rx_overhead

            if self.previous_tx_packets:
                self.statistics['tx_bytes'] = stats['tx']['bytes']/STATISTICS_INTERVAL - self.previous_tx_bytes + tx_overhead

            if self.statistics['rx_bytes'] < 0:
                self.statistics['rx_bytes'] = 0

            if self.statistics['tx_bytes'] < 0:
                self.statistics['tx_bytes'] = 0

            self.previous_rx_bytes = stats['rx']['bytes'] if stats['rx']['bytes'] >=0 else 0
            self.previous_tx_bytes = stats['tx']['bytes'] if stats['tx']['bytes'] >=0 else 0

            self.previous_rx_packets = stats['rx']['packets']
            self.previous_tx_packets = stats['tx']['packets']

        self.last_stats = stats
        self.updateEchoCancellerStatistics()

    @objc.python_method
    def updateEchoCancellerStatistics(self):
        # Sample the software echo canceller every EC_STATISTICS_INTERVAL
        # seconds while connected and log it (debug log, plus one line at the
        # end of the call). Uses sipsimple AudioMixer.ec_statistics; full data
        # needs pjsip patch 09_aec. Older sipsimple builds lack the property.
        if self.status != STREAM_CONNECTED or not self.stream:
            return
        self.ec_stats_counter += 1
        if self.ec_stats_counter % EC_STATISTICS_INTERVAL:
            return
        try:
            ec_stats = self.stream.mixer.ec_statistics
        except AttributeError:
            # sipsimple built without AudioMixer.ec_statistics; say so once
            # per run instead of silently showing nothing.
            if not AudioController._ec_stats_unavailable_logged:
                AudioController._ec_stats_unavailable_logged = True
                BlinkLogger().log_info("Echo canceller statistics are not available: the bundled sipsimple has no AudioMixer.ec_statistics (rebuild python3-sipsimple)")
            return
        except Exception as e:
            self.sessionController.log_debug("Could not read echo canceller statistics: %s" % e)
            return
        if not ec_stats:
            return
        self.ec_stats_last = ec_stats
        self.sessionController.log_debug("Echo canceller: %s" % (ec_stats.get('info') or ec_stats))
        # Rendered in the RTP tab of the debug window (DebugWindow.py).
        self.notification_center.post_notification("BlinkAudioEchoCancellerStatistics", sender=self,
                                                   data=NotificationData(statistics=ec_stats, final=False))

    @objc.python_method
    def updateDuration(self):
        if not self.session:
            return

        if self.zrtp_show_verify_phrase:
            self.elapsed.setStringValue_(NSLocalizedString("Authentication String:", "Label"))
            return

        if self.session.end_time:
            now = self.session.end_time
        else:
            now = ISOTimestamp.now()

        if self.session.start_time and now >= self.session.start_time:
            elapsed = now - self.session.start_time
            self.duration = elapsed.seconds
            h = elapsed.seconds / (60*60)
            m = (elapsed.seconds / 60) % 60
            s = elapsed.seconds % 60
            text = "%02i:%02i:%02i" % (h,m,s)
            #speed = self.statistics['rx_bytes']
            #speed_text = '   %s/s' % format_size(speed, bits=True) if speed else ''
            #text = text + speed_text
            self.elapsed.setStringValue_(text)
        else:
            if self.status == STREAM_CONNECTING and self.sessionController.routes:
                if time.time() - self.timestamp < 2.1:
                    # for the first two seconds display the selected account
                    label = self.sessionController.account.gui.account_label or self.sessionController.account.id if self.sessionController.account is not BonjourAccount() else "Bonjour"
                    self.elapsed.setStringValue_(label)
                else:
                    route = self.sessionController.routes[0]
                    dest = "%s:%s" % (route.uri.transport.decode().upper(), route.uri.host.decode())
                    self.elapsed.setStringValue_(dest)
            elif self.status == STREAM_RINGING:
                self.updateAudioStatusWithSessionState(NSLocalizedString("Ringing...", "Audio status label"))
            else:
                label = self.sessionController.account.gui.account_label or self.sessionController.account.id if self.sessionController.account is not BonjourAccount() else "Bonjour"
                self.elapsed.setStringValue_(label)

    @objc.python_method
    def updateTileStatistics(self):
        if not self.session:
            return

        self.updateDuration()

        if self.stream:
            settings = SIPSimpleSettings()

            jitter = self.statistics['jitter']
            rtt = self.statistics['rtt']
            loss_rx = self.statistics['loss_rx']
            loss_tx = self.statistics['loss_tx']

            if self.jitter_history is not None:
                self.jitter_history.append(jitter)
            if self.rtt_history is not None:
                self.rtt_history.append(rtt)
            if self.loss_rx_history is not None:
                self.loss_rx_history.append(loss_rx)
            if self.loss_tx_history is not None:
                self.loss_tx_history.append(loss_tx)
            if self.rx_speed_history is not None:
                self.rx_speed_history.append(self.statistics['rx_bytes'] * 8)
            if self.tx_speed_history is not None:
                self.tx_speed_history.append(self.statistics['tx_bytes'] * 8)

            text = ""
            qos_data = NotificationData()
            qos_data.latency = '0ms'
            qos_data.packet_loss_rx = '0%'
            send_qos_notify = False
            if rtt > settings.gui.rtt_threshold:
                if rtt > 1000:
                    latency = '%.1f' % (float(rtt)/1000.0)
                    text += NSLocalizedString("%ss Latency", "Label") % latency
                    send_qos_notify = True
                    qos_data.latency = '%ss' % latency
                else:
                    text += NSLocalizedString("%dms Latency", "Label") % rtt
                    send_qos_notify = True
                    qos_data.latency = '%sms' % rtt

            if loss_rx > 3:
                text += " " + NSLocalizedString("%d%% Loss", "Label") % loss_rx + ' RX'
                qos_data.packet_loss_rx = '%d%%' % loss_rx
                send_qos_notify = True

            if send_qos_notify:
                self.info.setStringValue_(text)
                if not self.audio_has_quality_issues:
                    self.notification_center.post_notification("AudioSessionHasQualityIssues", sender=self, data=qos_data)
                self.audio_has_quality_issues = True
            else:
                if self.audio_has_quality_issues:
                    self.notification_center.post_notification("AudioSessionQualityRestored", sender=self, data=qos_data)
                self.audio_has_quality_issues = False
                self.info.setStringValue_("")

        else:
            self.info.setStringValue_("")

    def menuWillOpen_(self, menu):
        if menu == self.encryptionMenu:
            # sded encrypted
            item = menu.itemWithTag_(11)
            item.setHidden_(self.zrtp_active or not self.encryption_active)

            # Compact two-state title — same convention the InfoPanel
            # updateAudioStatus uses:
            #   "zRTP with SAS: XYZW"  when Sylk-ZRTP key-active
            #   "SDES"                  otherwise (SDES-only).
            try:
                sylk = self.sessionController.encryption.get('audio', {}) \
                    if self.sessionController else {}
                sylk_state = sylk.get('sylk_zrtp')
                sas = sylk.get('sylk_zrtp_sas')
                if not item.isHidden():
                    if sylk_state == 'active' and sas:
                        item.setTitle_('zRTP with SAS: %s' % sas)
                    elif sylk_state == 'active':
                        item.setTitle_('zRTP')
                    else:
                        enc_type = self.stream.encryption.type
                        if enc_type and enc_type.startswith('SRTP/SDES'):
                            item.setTitle_('SDES')
                        else:
                            item.setTitle_(enc_type or 'Encrypted')
            except Exception:
                pass

            # not encrypted
            item = menu.itemWithTag_(31)
            item.setHidden_(self.encryption_active)
            item.setEnabled_(False)

        elif menu == self.transferMenu:
            while menu.numberOfItems() > 1:
                menu.removeItemAtIndex_(1)
                
            if self.isActive:
                for session_controller in (s for s in self.sessionControllersManager.sessionControllers if s is not self.sessionController and type(self.sessionController.account) == type(s.account) and s.hasStreamOfType("audio") and s.streamHandlerOfType("audio").canTransfer):
                    item = menu.addItemWithTitle_action_keyEquivalent_(session_controller.displayTitleLong, "userClickedTransferMenuItem:", "")
                    item.setIndentationLevel_(1)
                    item.setTarget_(self)
                    item.setRepresentedObject_(session_controller)
    
                item = menu.addItemWithTitle_action_keyEquivalent_(NSLocalizedString("A contact by dragging this audio call over it", "Menu item"), "", "")
                item.setIndentationLevel_(1)
                item.setEnabled_(False)
    
                # use typed search text as blind transfer destination
                target = NSApp.delegate().contactsWindowController.searchBox.stringValue()
                if target:
                    parsed_target = normalize_sip_uri_for_outgoing_session(target, self.sessionController.account)
                    if parsed_target:
                        from ContactMangler import mangled_text
                        item = menu.addItemWithTitle_action_keyEquivalent_(mangled_text(format_identity_to_string(parsed_target)), "userClickedBlindTransferMenuItem:", "")
                        item.setIndentationLevel_(1)
                        item.setTarget_(self)
                        item.setRepresentedObject_(parsed_target)
        else:
            aor_supports_chat = True

            can_propose = self.status == STREAM_CONNECTED and self.sessionController.canProposeMediaStreamChanges()

            # allowsStreamOfType applies chat.enable_msrp_chat to a one-to-one
            # call while leaving a conference call alone -- adding chat to a
            # room is part of the conference, not a private chat session.
            can_add_chat = self.sessionController.allowsStreamOfType('chat')

            item = menu.itemWithTag_(10) # add Chat
            item.setEnabled_(can_propose and can_add_chat and aor_supports_chat)
            if not self.sessionController.hasStreamOfType("chat"):
                item.setTitle_(NSLocalizedString("Add Chat", "Menu item"))
                item.setEnabled_(can_add_chat and self.sessionController.canProposeMediaStreamChanges())
            else:
                chatStream = self.sessionController.streamHandlerOfType("chat")
                if chatStream:
                    if chatStream.status == STREAM_CONNECTED:
                        item.setTitle_(NSLocalizedString("Remove chat", "Menu item"))
                        item.setEnabled_(self.sessionController.canProposeMediaStreamChanges())
                    elif chatStream.status in (STREAM_RINGING, STREAM_PROPOSING, STREAM_WAITING_DNS_LOOKUP):
                        item.setTitle_(NSLocalizedString("Cancel", "Menu item"))
                        item.setEnabled_(True)
                    else:
                        item.setTitle_(NSLocalizedString("Add chat", "Menu item"))
                        item.setEnabled_(self.sessionController.canProposeMediaStreamChanges())
            item = menu.itemWithTag_(14) # add Video
            item.setEnabled_(can_propose and self.sessionControllersManager.isMediaTypeSupported('video'))
            item.setHidden_(not(self.sessionControllersManager.isMediaTypeSupported('video')))
            video_stream = self.sessionController.streamHandlerOfType("video")
            
            if not self.sessionController.hasStreamOfType("video"):
                item.setTitle_(NSLocalizedString("Add Video", "Menu item"))
                item.setEnabled_(self.sessionController.canProposeMediaStreamChanges())
            else:
                if video_stream:
                    if video_stream.status == STREAM_CONNECTED:
                        item.setTitle_(NSLocalizedString("Remove video", "Menu item"))
                        item.setEnabled_(self.sessionController.canProposeMediaStreamChanges())
                    elif video_stream.status in (STREAM_RINGING, STREAM_PROPOSING, STREAM_WAITING_DNS_LOOKUP):
                        item.setTitle_(NSLocalizedString("Cancel", "Menu item"))
                        item.setEnabled_(True)
                    else:
                        item.setTitle_(NSLocalizedString("Add video", "Menu item"))
                        item.setEnabled_(self.sessionController.canProposeMediaStreamChanges() or self.sessionController.canStartSession())

            # Show video: the window may be minimized or lost behind others.
            # Added here, the menu comes from a nib in several languages.
            show_item = menu.itemWithTag_(17)
            if show_item is None:
                show_item = menu.insertItemWithTitle_action_keyEquivalent_atIndex_(
                    NSLocalizedString("Show video", "Menu item"), "userClickedSessionMenuItem:", "", menu.indexOfItemWithTag_(14))
                show_item.setTag_(17)
                show_item.setTarget_(self)
            has_window = bool(video_stream and video_stream.status == STREAM_CONNECTED
                              and self.sessionController.video_consumer == "standalone")
            show_item.setHidden_(not has_window)
            show_item.setEnabled_(has_window)

            d_item = menu.itemWithTag_(16) # detach video
            d_item.setEnabled_(video_stream and video_stream.status == STREAM_CONNECTED and self.sessionController.video_consumer == "audio")
            d_item.setHidden_(not(video_stream and self.sessionController.video_consumer == "audio"))

            item = menu.itemWithTag_(20) # add to contacts
            item.setEnabled_(not self.contact and self.sessionController.account is not BonjourAccount())
            item = menu.itemWithTag_(30)
            item.setEnabled_(True if self.sessionController.session is not None and self.sessionController.session.state is not None else False)
            item.setTitle_(NSLocalizedString("Hide Session Information", "Menu item") if self.sessionController.info_panel is not None and self.sessionController.info_panel.window.isVisible() else NSLocalizedString("Show Session Information", "Menu item"))

            can_move_conference_to_server = self.isConferencing and AccountManager().default_account is not BonjourAccount()
            item = menu.itemWithTag_(40) # move conference to server
            index = menu.indexOfItem_(item)
            delimiter_item = menu.itemAtIndex_(index - 1)
            if can_move_conference_to_server:
                item.setHidden_(False)
                item.setEnabled_(True)
                delimiter_item.setHidden_(False)
            else:
                item.setHidden_(True)
                delimiter_item.setHidden_(True)

            item = menu.itemWithTag_(41) # dnd until end
            item.setState_(NSOnState if self.sessionController.do_not_disturb_until_end else NSOffState)

    @objc.IBAction
    def userClickedSessionMenuItem_(self, sender):
        tag = sender.tag()
        if tag == 10: # add chat
            if not self.sessionController.hasStreamOfType("chat"):
                NSApp.delegate().contactsWindowController.drawer.close()
                self.sessionController.addChatToSession()
            else:
                chatStream = self.sessionController.streamHandlerOfType("chat")
                if chatStream:
                    if chatStream.status in (STREAM_IDLE, STREAM_FAILED):
                        self.sessionController.startChatSession()
                    else:
                        self.sessionController.removeChatFromSession()
                else:
                    self.sessionController.removeChatFromSession()
        elif tag == 14: # add video
            if not self.sessionController.hasStreamOfType("video"):
                self.sessionController.addVideoToSession()
            else:
                video_stream = self.sessionController.streamHandlerOfType("video")
                if video_stream:
                    if video_stream.status in (STREAM_IDLE, STREAM_FAILED):
                        self.sessionController.startVideoSession()
                    else:
                        self.sessionController.removeVideoFromSession()
                else:
                    self.sessionController.removeVideoFromSession()
        elif tag == 17: # show video
            video_stream = self.sessionController.streamHandlerOfType("video")
            if video_stream:
                video_stream.raiseVideoWindow()
        elif tag == 16: # detach video
            self.sessionController.setVideoConsumer("standalone")
        elif tag == 20: # add to contacts
            if hasattr(self.sessionController.remoteIdentity, "display_name"):
                display_name = self.sessionController.remoteIdentity.display_name
            else:
                display_name = None
            NSApp.delegate().contactsWindowController.addContact(uris=[(self.sessionController.target_uri, 'sip')], name=display_name)
            sender.setEnabled_(not self.contact and self.sessionController.account is not BonjourAccount())
        elif tag == 30: #
            if self.sessionController.info_panel is not None:
                self.sessionController.info_panel.toggle()
        elif tag == 40: #
            NSApp.delegate().contactsWindowController.moveConferenceToServer()
        elif tag == 41: #
            self.sessionController.do_not_disturb_until_end = not self.sessionController.do_not_disturb_until_end

    @objc.IBAction
    def userClickedTransferMenuItem_(self, sender):
        target_session_controller = sender.representedObject()
        self.sessionController.log_info('Initiating call transfer from %s to %s' % (self.sessionController.titleLong, target_session_controller.titleLong))
        try:
            target_contact_uri = target_session_controller.session._invitation.remote_contact_header.uri
        except AttributeError:
            target_uri = target_session_controller.target_uri
        else:
            target_uri = target_contact_uri if 'gr' in target_contact_uri.parameters else target_session_controller.target_uri
        self.sessionController.transferSession(target_uri, target_session_controller)

    @objc.IBAction
    def userClickedBlindTransferMenuItem_(self, sender):
        uri = sender.representedObject()
        self.sessionController.log_info('Initiating blind call transfer from %s to %s' % (self.sessionController.titleLong, uri))
        self.transferSession(uri)

    @objc.IBAction
    def userClickedSessionInfoButton_(self, sender):
        if self.sessionController.info_panel is not None:
            self.sessionController.info_panel.toggle()

    @objc.python_method
    def update_encryption_icon(self):
        if self.zrtp_active:
            if self.zrtp_verified:
                image = 'locked-green'
            else:
                image = 'locked-orange'
        elif self.srtp_active:
            image = 'locked-green'
        else:
            image = 'unlocked-darkgray'
        self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_(image), self.encryption_segment)

    @objc.IBAction
    def userClickedSegmentButton_(self, sender):
        segment = sender.selectedSegment()
        action = None

        if sender == self.segmentedConferenceButtons:
            if segment == self.conference_hold_segment:
                action = 'hold'
            elif segment == self.conference_record_segment:
                action = 'record'
            elif segment == self.conference_hangup_segment:
                action = 'hangup'
            elif segment == self.conference_mute_segment:
                action = 'mute_conference'
        elif sender == self.segmentedButtons:
            if segment == self.encryption_segment:
                action = 'enc'
            elif segment == self.hold_segment:
                action = 'hold'
            elif segment == self.transfer_segment:
                action = 'take_over_answering_machine' if self.answeringMachine else 'call_transfer'
            elif segment == self.record_segment:
                action = 'record'
            elif segment == self.hangup_segment:
                action = 'hangup'

        if action == 'hold':
            if self.holdByLocal:
                self.view.setSelected_(True)
                self.unhold()
            else:
                self.hold()
        elif action == 'record':
            if self.stream.recorder is not None:
                self.stream.stop_recording()
            else:
                self.startAudioRecording()
        elif action == 'hangup':
            # the whole session ends (chat, files, video with it), not just its audio
            self.user_hanged_up = True
            if len(self.sessionController.streamHandlers) > 1:
                self.ending_session = True
                self.sessionController.end()
            else:
                self.end()
            sender.setSelected_forSegment_(False, self.hangup_segment)
        elif action == 'mute_conference':
            # mute (in conference)
            self.mutedInConference = not self.mutedInConference
            self.stream.muted = self.mutedInConference
            sender.setImage_forSegment_(NSImage.imageNamed_("muted" if self.mutedInConference else "mute"), self.conference_mute_segment)
        elif action == 'call_transfer':
            point = sender.window().convertScreenToBase_(NSEvent.mouseLocation())
            point.y -= NSHeight(sender.frame())
            event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                    NSLeftMouseUp, point, 0, NSDate.timeIntervalSinceReferenceDate(), sender.window().windowNumber(),
                    sender.window().graphicsContext(), 0, 1, 0)
            NSMenu.popUpContextMenu_withEvent_forView_(self.transferMenu, event, sender)
        elif action == 'enc':
            if self.zrtp_active:
                if self.zrtp_controller is None:
                    self.zrtp_controller = ZRTPAuthentication(self)
                self.zrtp_controller.open()
            else:
                point = sender.window().convertScreenToBase_(NSEvent.mouseLocation())
                point.y -= NSHeight(sender.frame())
                event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                          NSLeftMouseUp, point, 0, NSDate.timeIntervalSinceReferenceDate(), sender.window().windowNumber(),
                          sender.window().graphicsContext(), 0, 1, 0)
                NSMenu.popUpContextMenu_withEvent_forView_(self.encryptionMenu, event, sender)
        elif action == 'take_over_answering_machine':
            if self.holdByLocal:
                self.view.setSelected_(True)
                self.unhold()
            self.answerCall()

    @objc.python_method
    def startAudioRecording(self):
        settings = SIPSimpleSettings()
        session = self.sessionController.session
        direction = session.direction
        remote = "%s@%s" % (session.remote_identity.uri.user, session.remote_identity.uri.host)
        filename = "%s-%s.wav" % (datetime.datetime.now().strftime("%Y%m%d-%H%M%S"), remote)
        path = os.path.join(settings.audio.directory.normalized, session.account.id)
        self.recording_path=os.path.join(path, filename)
        self.stream.start_recording(self.recording_path)

    @objc.python_method
    def addRecordingToHistory(self, filename):
        entry = self._recordingHistoryEntry(filename)
        if entry is not None:
            self._writeRecordingHistoryEntry(entry)

    @objc.python_method
    def _writeRecordingHistoryEntry(self, entry):
        args, kwargs = entry
        self.sessionController.log_info('Recording filed as a legacy history entry: '
                                        'it did not reach the conversation as a transfer')
        self.add_to_history(*args, **kwargs)

    @objc.python_method
    def _recordingHistoryEntry(self, filename):
        """The legacy recording row, captured while the session is still here.

        Captured at stop time and written later, if at all: the transfer path
        decides seconds afterwards, when the session may be gone.
        """
        message = "<h3>Audio Call Recorded</h3>"
        message += "<p>%s" % filename
        message += "<p><audio src='%s' controls='controls'>" %  urllib.parse.quote(filename)
        media_type = 'audio-recording'
        local_uri = format_identity_to_string(self.sessionController.account)
        remote_uri = (self.sessionController.bonjour_instance_id()
                      or format_identity_to_string(self.sessionController.target_uri))

        # A recording belongs to a call, so it is filed the way that call was.
        # This used to be hardcoded 'incoming', and addressed from the remote
        # party TO the remote party -- which is nobody's conversation. Now
        # that recordings render in the timeline alongside the messages, both
        # were about to become visible.
        try:
            direction = self.sessionController.session.direction or 'incoming'
        except AttributeError:
            direction = 'incoming'
        status = 'delivered'
        if direction == 'outgoing':
            cpim_from = local_uri
            cpim_to = remote_uri
        else:
            cpim_from = remote_uri
            cpim_to = local_uri
        timestamp = str(ISOTimestamp.now())

        try:
            call_id = self.sessionController.session.call_id or ''
        except AttributeError:
            call_id = ''

        return ((media_type, local_uri, remote_uri, direction, cpim_from, cpim_to,
                 timestamp, message, status), {'call_id': call_id})

    @objc.python_method
    def shareRecordingWithOwnDevices(self, filename):
        """Put a finished call recording in the conversation as a transfer.

        Addressed to this account, not to the person on the call: where the
        account can carry it, the recording goes up so that the rest of MY
        devices can play it, and the other party -- who was there -- is sent
        nothing. The bubble is filed in the conversation with them all the
        same, because that is where anyone would look for the recording of a
        call with them.

        Where the account CANNOT carry it -- a PSTN gateway, a plain SIP
        proxy, no API token yet -- the recording is filed on this device and
        nowhere else, and the bubble says so by simply being there. Still no
        upload, still nothing sent to the other party; see
        SMSViewController.fileCallRecordingLocally.

        This half only decides WHETHER to, because it runs on the GUI
        thread with the call still tearing down. The file is not touched
        here: it is not finished yet.
        """
        try:
            if not filename:
                return
            # The row the History Viewer lists, held back: written only if the
            # recording does not end up as a bubble in the conversation.
            fallback = None
            try:
                fallback = self._recordingHistoryEntry(filename)
            except Exception as e:
                self.sessionController.log_error('Cannot describe the recording: %s' % e)
            account = self.sessionController.account
            if account is None:
                if fallback is not None:
                    self._writeRecordingHistoryEntry(fallback)
                return
            instance_id = None
            if isinstance(account, BonjourAccount):
                # Kept on this device, in the timeline of the conversation with
                # the neighbour, filed under its instance id: never uploaded,
                # never sent, never under the address it answered on today.
                instance_id = self.sessionController.bonjour_instance_id()
                if not instance_id:
                    self.sessionController.log_info('Recording kept as a history entry: '
                                                    'no instance id for the Bonjour neighbour')
                    if fallback is not None:
                        self._writeRecordingHistoryEntry(fallback)
                    return

            # An account with no transfer service is NOT a reason to stop
            # here. It used to be, and the result was that a recorded PSTN
            # call left a call bubble, a file on disc, and nothing joining
            # them: the recording existed only as a path in the log.
            #
            # The hazard that guard was protecting against is real but
            # narrower than the guard was -- sendFile's fallback for a
            # serviceless account is to offer the file to the OTHER PARTY
            # over MSRP, and they were on the call; sending them the
            # recording is the one thing this must never do. So the
            # decision moved to where the roads actually fork:
            # sendCallRecording files the recording locally instead, and
            # never reaches sendFile at all. Nothing is offered to anybody.
            display_name = format_identity_to_string(self.sessionController.remoteIdentity,
                                                     check_contact=True, format='compact')
            self._prepareRecordingForSharing(filename, account,
                                             self.sessionController.target_uri, display_name,
                                             fallback=fallback, instance_id=instance_id)
        except Exception as e:
            self.sessionController.log_error('Cannot share the recording: %s' % e)
            if fallback is not None:
                self._writeRecordingHistoryEntry(fallback)

    @objc.python_method
    @run_in_green_thread
    def _prepareRecordingForSharing(self, filename, account, target, display_name, fallback=None, instance_id=None):
        """Wait for the file, then make it the shape a voice note is.

        Both halves are why this is not done in the notification handler.

        FINISH, because the file the notification announces is not a
        playable one. sipsimple hands the WAV port to its mixer to be
        freed on the mixer's own thread, pjmedia writes the RIFF and data
        lengths from that free, and on this path the free does not arrive:
        ten seconds after the stop the header still declares zero bytes of
        audio, which is kAudioFileInvalidFileError to every player on the
        system -- including the one in Blink's own call history. So the
        recording is given a moment to finish itself and then finished
        here, in place, by writing the two lengths the file's own size
        already implies.

        CONVERT, because a call recording should be the same kind of file
        as a voice note: AAC in an .m4a at mobile's settings, which plays
        in the transcript, on a phone, and anywhere else, at a fifteenth
        of the bytes. If the conversion cannot be done the PCM is shared
        as it is -- a large recording beats no recording.
        """
        from AudioRecorder import (wait_for_wave, wave_duration, finalise_wave,
                                   to_recording_format)
        from AudioPlayback import derive_peaks
        # all of it blocks (polling the file, rewriting its header, afconvert): in a thread of its
        # own, not in this green thread, which runs in the reactor thread (SIP, DNS lookups)
        try:
            wait_for_thread(wait_for_wave, filename)
            # Whatever the wait concluded: finalise_wave hands back the
            # path unchanged when the header was already right, so this
            # costs a header read on the builds where the recorder does
            # come back to write it.
            recording = wait_for_thread(finalise_wave, filename)
            if recording is None:
                self.sessionController.log_error(
                    'Not sharing %s: it is not a recording this can read' % filename)
                if fallback is not None:
                    self._writeRecordingHistoryEntry(fallback)
                return
            duration = wait_for_thread(wave_duration, recording)
            # Measured from the PCM, before the conversion: it is the same
            # sound either way, and reading the file we already have beats
            # decoding the AAC back again. Blocking, which is why this
            # runs here rather than anywhere near the GUI thread.
            peaks = wait_for_thread(derive_peaks, recording)
            converted = wait_for_thread(to_recording_format, recording)
            # Only what WE made is ours to delete afterwards: the repair
            # usually happens in the user's own file, which stays.
            repaired = recording if recording != filename else None
            if converted and repaired:
                try:
                    os.remove(repaired)     # it existed to be converted from
                except OSError:
                    pass
                repaired = None
            self._shareRecording(converted or recording, duration, peaks, account,
                                 target, display_name,
                                 temporary=converted or repaired, fallback=fallback,
                                 instance_id=instance_id)
        except Exception as e:
            self.sessionController.log_error('Cannot prepare the recording: %s' % e)
            if fallback is not None:
                self._writeRecordingHistoryEntry(fallback)

    @objc.python_method
    @run_in_gui_thread
    def _shareRecording(self, path, duration, peaks, account, target, display_name,
                        temporary=None, fallback=None, instance_id=None):
        """Hand the finished file to the conversation with that contact."""
        viewer = None
        try:
            from SMSWindowManager import SMSWindowManager
            viewer = SMSWindowManager().viewerForTarget(target, display_name, account, instance_id=instance_id)
            if viewer is None:
                if fallback is not None:
                    self._writeRecordingHistoryEntry(fallback)
                return
            if instance_id:
                # a Bonjour neighbour: this device only
                transfer_id = viewer.fileCallRecordingLocally(path, duration=duration, peaks=peaks)
            else:
                transfer_id = viewer.sendCallRecording(path, duration=duration, peaks=peaks)
            self.sessionController.log_info(
                'Recording of the call with %s shared with this account as %s'
                % (target, transfer_id or 'nothing'))
            if not transfer_id and fallback is not None:
                self._writeRecordingHistoryEntry(fallback)
        except Exception as e:
            self.sessionController.log_error('Cannot share the recording: %s' % e)
            if fallback is not None:
                self._writeRecordingHistoryEntry(fallback)
            return
        finally:
            # The converted copy was only ever a way to hand the bytes
            # over: the conversation has filed its own copy by now. Unless
            # filing FAILED, in which case the transfer is reading this
            # very file and it has to stay until the upload is done.
            if temporary and temporary != getattr(viewer, 'last_transfer_source', None):
                try:
                    os.remove(temporary)
                except OSError:
                    pass

    @objc.python_method
    def updateTransferProgress(self, msg):
        self.updateAudioStatusWithSessionState(msg)

    @objc.python_method
    def add_to_history(self, media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, status, call_id=''):
        # Carries the call id so a recording row can be joined to the call it
        # belongs to -- which is also what would let the direction of stored
        # recordings be recovered, the one thing the version 16 migration
        # could not do.
        return ChatHistory().add_message(str(uuid.uuid1()), media_type, local_uri, remote_uri, direction, cpim_from, cpim_to, timestamp, message, "html", "0", status, call_id=call_id)

    @objc.python_method
    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification.sender, notification.data)

    @objc.python_method
    def _NH_RTPStreamDidTimeout(self, sender, data):
        if self.sessionController.account.rtp.hangup_on_timeout:
            self.sessionController.log_info('Audio stream timeout')
            self.hangup_reason = NSLocalizedString("Audio Timeout", "Audio status label")
            self.updateAudioStatusWithSessionState(self.hangup_reason, True)
            self.end()

    @objc.python_method
    def _NH_RTPStreamICENegotiationDidFail(self, sender, data):
        reason = data.reason.decode() if isinstance(data.reason, bytes) else data.reason
        self.sessionController.log_info('Audio ICE negotiation failed: %s' % reason)
        self.updateAudioStatusWithSessionState(NSLocalizedString("ICE Negotiation Failed", "Audio status label"), True)
        self.ice_negotiation_status = reason
        # TODO: remove stream if the reason is that all candidates failed probing? We got working audio even after this failure using the media relay, so perhaps we can remove the stream a bit later, after we wait to see if media did start or not...
        #self.end()

    @objc.python_method
    def _NH_RTPStreamICENegotiationDidSucceed(self, sender, data):
        self.sessionController.log_info('Audio ICE negotiation succeeded')
        self.sessionController.log_info('Audio RTP endpoints: %s:%d (%s) <-> %s:%d (%s)' % (self.stream.local_rtp_address,
                                                                                             self.stream.local_rtp_port,
                                                                                             ice_candidates[self.stream.local_rtp_candidate.type.lower()],
                                                                                             self.stream.remote_rtp_address,
                                                                                             self.stream.remote_rtp_port,
                                                                                             ice_candidates[self.stream.remote_rtp_candidate.type.lower()]))

        if self.stream.local_rtp_candidate.type.lower() != 'relay' and self.stream.remote_rtp_candidate.type.lower() != 'relay':
            self.sessionController.log_info('Audio stream is peer to peer')
        else:
            self.sessionController.log_info('Audio stream is relayed by server')

        self.ice_negotiation_status = 'Success'

    @objc.python_method
    def _NH_BlinkAudioStreamUnholdRequested(self, sender, data):
        if sender is self or (sender.isConferencing and self.isConferencing):
            return
        if self.isConferencing:
            NSApp.delegate().contactsWindowController.holdConference()
        elif not sender.isConferencing:
            self.hold()

    @objc.python_method
    def _NH_AudioStreamDidStartRecording(self, sender, data):
        self.sessionController.log_info('Start recording audio to %s\n' % data.filename)
        self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("recording1"), self.record_segment)
        self.segmentedConferenceButtons.setImage_forSegment_(NSImage.imageNamed_("recording1"), self.conference_record_segment)

    @objc.python_method
    def _NH_AudioStreamDidStopRecording(self, sender, data):
        self.sessionController.log_info('Stop recording audio to %s\n' % data.filename)
        self.segmentedButtons.setImage_forSegment_(NSImage.imageNamed_("record"), self.record_segment)
        self.segmentedConferenceButtons.setImage_forSegment_(NSImage.imageNamed_("record"), self.conference_record_segment)
        # The legacy 'audio-recording' row is written only when the recording
        # does NOT reach the conversation as a transfer bubble -- both at once
        # drew the same recording twice. See shareRecordingWithOwnDevices.
        self.shareRecordingWithOwnDevices(data.filename)

        nc_title = NSLocalizedString("Audio Call Recorded", "System notification title")
        nc_subtitle = format_identity_to_string(self.sessionController.remoteIdentity, check_contact=True, format='full')
        nc_body = NSLocalizedString("This audio call has been recorded", "System notification body")
        NSApp.delegate().gui_notify(nc_title, nc_body, nc_subtitle)

    @objc.python_method
    def _NH_RTPStreamDidChangeHoldState(self, sender, data):
        self.sessionController.log_info("%s requested %s"%(data.originator.title(),(data.on_hold and "hold" or "unhold")))
        if data.originator != "local":
            self.holdByRemote = data.on_hold
            self.changeStatus(self.status)
            self.notification_center.post_notification("BlinkAudioStreamChangedHoldState", sender=self)
        else:
            if data.on_hold:
                tip = "Activate"
            else:
                tip = "Hold"
            self.segmentedButtons.cell().setToolTip_forSegment_(tip, self.hold_segment)
            if data.on_hold and not self.holdByLocal:
                self.hold()

    @objc.python_method
    def _NH_MediaStreamDidStart(self, sender, data):
        # Explicit notification trace for the RTP / SIP info window.
        self.sessionController.log_info("MediaStreamDidStart")
        codec = beautify_audio_codec(self.stream.codec)
        self.sessionController.log_info("Audio stream established to %s:%s using %s codec" % (self.stream.remote_rtp_address, self.stream.remote_rtp_port, codec))
        try:
            self.sessionController.record_codec('audio', self.stream.codec, self.stream.sample_rate)
        except Exception as e:
            self.sessionController.log_error("Cannot record audio codec: %s" % e)
        # Surface the account's stored RTP encryption fields verbatim AND
        # the actual stream-level negotiation result.  More verbose than
        # the previous one-line collapsed form because:
        #   - the Blink "Encryption" dropdown's "Disabled" label maps to
        #     key_negotiation rather than to enabled=False, so logging
        #     only the boolean was misleading.
        #   - audio and video may end with different encryption.type
        #     values (SDES wins one, ZRTP the other) - per-stream
        #     logging makes that diagnosable.
        #   - the negotiated type is what actually keys the SRTP context;
        #     "configured = sdes_optional, negotiated = ZRTP" is a real
        #     case we hit on Sylk Mobile -> Sylk Server topology.
        # BonjourAccount doesn't have rtp.encryption, so guard.
        account = self.sessionController.account
        rtp_enc = getattr(getattr(account, 'rtp', None), 'encryption', None)
        try:
            negotiated_type = self.stream.encryption.type
            negotiated_active = self.stream.encryption.active
            negotiated_cipher = getattr(self.stream.encryption, 'cipher', None)
        except Exception:
            negotiated_type = '?'
            negotiated_active = '?'
            negotiated_cipher = None
        if rtp_enc is None:
            if isinstance(negotiated_cipher, (bytes, bytearray)):
                negotiated_cipher = negotiated_cipher.decode('ascii', errors='replace')
        
            self.sessionController.log_info(
                "RTP encryption: account=n/a (BonjourAccount?), "
                "stream negotiated=%s active=%s cipher=%s"
                % (negotiated_type, negotiated_active, negotiated_cipher or '(n/a)'))
        else:
            enabled = getattr(rtp_enc, 'enabled', False)
            key_neg = getattr(rtp_enc, 'key_negotiation', None) or '(unset)'
            self.sessionController.log_info(
                "RTP encryption: account enabled=%s key_negotiation=%s, "
                "stream negotiated=%s active=%s cipher=%s"
                % (enabled, key_neg, negotiated_type, negotiated_active,
                   negotiated_cipher or '(n/a)'))

        self.updateTileStatistics()

        self.changeStatus(STREAM_CONNECTED)
        if not self.isActive and not self.answeringMachine:
            self.session.hold()

        self.updateTootip()

        self.sessionInfoButton.setEnabled_(True)
        if self.sessionController.postdial_string is not None:
            call_in_thread('dtmf-io', self.send_postdial_string_as_dtmf)

        if NSApp.delegate().recording_enabled and self.sessionController.account.audio.auto_recording:
            self.startAudioRecording()

    @objc.python_method
    def updateTootip(self):
        if self.stream.local_rtp_address and self.stream.local_rtp_port and self.stream.remote_rtp_address and self.stream.remote_rtp_port:
            if self.encryption_active:
                enc_type = '%s %s' % (self.stream.encryption.type, self.stream.encryption.cipher)
            else:
                enc_type = NSLocalizedString("None", "Label")
            
            if self.stream.ice_active:
                self.audioStatus.setToolTip_('Audio RTP ICE endpoints \nLocal: %s:%d (%s)\nRemote: %s:%d (%s)\nEncryption: %s' % (self.stream.local_rtp_address, self.stream.local_rtp_port,
                    ice_candidates[self.stream.local_rtp_candidate.type.lower()],
                    self.stream.remote_rtp_address,
                    self.stream.remote_rtp_port,
                    ice_candidates[self.stream.remote_rtp_candidate.type.lower()],
                    enc_type))
            else:
                self.audioStatus.setToolTip_('Audio RTP endpoints \nLocal: %s:%d \nRemote: %s:%d\nEncryption: %s' % (self.stream.local_rtp_address,
                    self.stream.local_rtp_port,
                    self.stream.remote_rtp_address,
                    self.stream.remote_rtp_port,
                  enc_type))

    @objc.python_method
    def send_postdial_string_as_dtmf(self):
        time.sleep(2)
        for digit in self.sessionController.postdial_string:
            time.sleep(0.5)
            if digit == ',':
                self.sessionController.log_info("Wait 1s")
                time.sleep(1)
            else:
                self.send_dtmf(digit)

    @objc.python_method
    def _NH_MediaStreamDidNotInitialize(self, sender, data):
        if NSApp.delegate().contactsWindowController.window().isKeyWindow():
            NSApp.delegate().contactsWindowController.window().makeFirstResponder_(NSApp.delegate().contactsWindowController.searchBox)

        self.transfer_in_progress = False
        self.ice_negotiation_status = None
        self.holdByLocal = False
        self.holdByRemote = False
        self.rtt_history = None
        self.loss_rx_history = None
        self.loss_tx_history = None
        self.jitter_history = None
        self.sessionInfoButton.setEnabled_(False)
        self.invalidateTimers()

    @objc.python_method
    def _NH_MediaStreamWillEnd(self, sender, data):
        self.transfer_in_progress = False
        self.ice_negotiation_status = None
        self.holdByLocal = False
        self.holdByRemote = False
        self.rtt_history = None
        self.loss_rx_history = None
        self.loss_tx_history = None
        self.jitter_history = None
        self.sessionInfoButton.setEnabled_(False)
        self.invalidateTimers()
        if self.zrtp_controller:
            self.zrtp_controller.close()
            self.zrtp_controller = None

    @objc.python_method
    def _NH_MediaStreamDidEnd(self, sender, data):
        # Explicit notification trace for the RTP / SIP info window.
        self.sessionController.log_info("MediaStreamDidEnd")
        self.sessionController.log_info("Audio stream ended")
        if NSApp.delegate().contactsWindowController.window().isKeyWindow():
            NSApp.delegate().contactsWindowController.window().makeFirstResponder_(NSApp.delegate().contactsWindowController.searchBox)

        if self.sessionController.endingBy:
            pass # the session is being ended
        else:
            if self.status not in (STREAM_DISCONNECTING, STREAM_CANCELLING, STREAM_FAILED):
                # stream was negotiated away
                self.audioEndTime = time.time()
                if self.sessionController.hasStreamOfType("chat"):
                    self.changeStatus(STREAM_IDLE, NSLocalizedString("Audio Removed", "Audio status label"))
                else:
                    self.changeStatus(STREAM_IDLE, NSLocalizedString("Session Ended", "Audio status label"))

    @objc.python_method
    def _NH_RTPStreamICENegotiationStateDidChange(self, sender, data):
        if data.state == 'GATHERING':
            self.updateAudioStatusWithSessionState(NSLocalizedString("Gathering ICE Candidates...", "Audio status label"))
        elif data.state == 'NEGOTIATION_START':
            self.updateAudioStatusWithSessionState(NSLocalizedString("Connecting...", "Audio status label"))
        elif data.state == 'NEGOTIATING':
            self.updateAudioStatusWithSessionState(NSLocalizedString("Negotiating ICE...", "Audio status label"))
        elif data.state == 'GATHERING_COMPLETE':
            self.updateAudioStatusWithSessionState(NSLocalizedString("Gathering Complete", "Audio status label"))
        elif data.state == 'RUNNING':
            self.updateAudioStatusWithSessionState(NSLocalizedString("ICE Negotiation Succeeded", "Audio status label"))
        elif data.state == 'FAILED':
            self.updateAudioStatusWithSessionState(NSLocalizedString("ICE Negotiation Failed", "Audio status label"), True)

    @objc.python_method
    def _NH_BlinkSessionCancelledBeforeDNSLookup(self, sender, data):
        self.end()

    @objc.python_method
    def _NH_BlinkSessionDidStart(self, sender, data):
        self.stopRinging()

    @objc.python_method
    def _NH_BlinkSessionStartedEarlyMedia(self, sender, data):
        sender.log_info("Early media started by remote end-point")
        self.stopRinging()
        self.early_media = True

    @objc.python_method
    def _NH_BlinkDidRenegotiateStreams(self, sender, data):
        self.stopRinging()

    @objc.python_method
    def _NH_BlinkSessionGotProvisionalResponse(self, sender, data):
        # Show the reason phrase of a non-ringing provisional response in the
        # audio status line, e.g. "Push sent..." for the 110 that SIP Thor
        # returns while it waits for a pushed callee to register. Only while
        # we are still setting the call up -- once we are ringing or connected
        # the regular status text wins.
        if self.status not in (STREAM_WAITING_DNS_LOOKUP, STREAM_CONNECTING, STREAM_PROPOSING):
            return

        reason = data.reason
        if not reason:
            return

        self.updateAudioStatusWithSessionState('%s...' % reason.rstrip('.'))

    @objc.python_method
    def _NH_BlinkSessionGotRingIndication(self, sender, data):
        if self.early_media:
            return

        sender.log_info("Remote end-point is ringing")

        if self.outbound_ringtone is None:
            outbound_ringtone = SIPSimpleSettings().sounds.audio_outbound
            self.outbound_ringtone = WavePlayer(self.stream.mixer, outbound_ringtone.path, volume=outbound_ringtone.volume, loop_count=0, pause_time=5)
            self.stream.bridge.add(self.outbound_ringtone)
            self.outbound_ringtone.start()
        self.changeStatus(STREAM_RINGING)

    @objc.python_method
    def _NH_BlinkSessionDidFail(self, sender, data):
        if NSApp.delegate().contactsWindowController.window().isKeyWindow():
            NSApp.delegate().contactsWindowController.window().makeFirstResponder_(NSApp.delegate().contactsWindowController.searchBox)
        self.notification_center.remove_observer(self, sender=self.sessionController)
        self.notification_center.discard_observer(self, sender=self.stream)
        self.stopRinging()
        self.reset()

    @objc.python_method
    def _NH_BlinkSessionDidEnd(self, sender, data):
        if NSApp.delegate().contactsWindowController.window().isKeyWindow():
            NSApp.delegate().contactsWindowController.window().makeFirstResponder_(NSApp.delegate().contactsWindowController.searchBox)

        self.notification_center.remove_observer(self, sender=self.sessionController)
        self.notification_center.discard_observer(self, sender=self.stream)
        self.stopRinging()
        self.reset()

    @objc.python_method
    def _NH_BlinkSessionTransferNewIncoming(self, sender, data):
        self.transfer_in_progress = True

    _NH_BlinkSessionTransferNewOutgoing = _NH_BlinkSessionTransferNewIncoming

    @objc.python_method
    def _NH_BlinkSessionTransferDidStart(self, sender, data):
        self.updateTransferProgress(NSLocalizedString("Transferring...", "Audio status label"))

    @objc.python_method
    def _NH_BlinkSessionTransferDidEnd(self, sender, data):
        self.updateTransferProgress(NSLocalizedString("Transfer Succeeded", "Audio status label"))
        self.transferred = True
        self.transfer_in_progress = False

    @objc.python_method
    def _NH_BlinkSessionTransferDidFail(self, sender, data):
        self.updateTransferProgress(NSLocalizedString("Transfer Rejected (%s)", "Audio status label") % data.code if data.code in (486, 603) else NSLocalizedString("Transfer Failed (%s)", "Audio status label") % data.code)
        self.transfer_in_progress = False
        self.transfer_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(2.0, self, "transferFailed:", None, False)
        NSRunLoop.currentRunLoop().addTimer_forMode_(self.transfer_timer, NSRunLoopCommonModes)
        NSRunLoop.currentRunLoop().addTimer_forMode_(self.transfer_timer, NSEventTrackingRunLoopMode)

    @objc.python_method
    def _NH_BlinkSessionTransferGotProgress(self, sender, data):
        self.updateTransferProgress(NSLocalizedString("Transfer: %s", "Audio status label") % data.reason.capitalize())

    @objc.python_method
    def stopRinging(self):
        if self.outbound_ringtone is None:
            return

        self.outbound_ringtone.stop()
        try:
            self.stream.bridge.remove(self.outbound_ringtone)
        except ValueError:
            pass # there is currently a hack in the middleware which stops the bridge when the audio stream ends
        self.outbound_ringtone = None

    @objc.python_method
    def _NH_RTPStreamDidEnableEncryption(self, sender, data):
        self.update_encryption_icon()
        # sender.encryption.cipher is bytes from PJSIP — decode for a
        # readable log line ('AES_CM_128_HMAC_SHA1_80' instead of
        # "b'AES_CM_128_HMAC_SHA1_80'").
        cipher_str = sender.encryption.cipher
        if isinstance(cipher_str, (bytes, bytearray)):
            cipher_str = cipher_str.decode('ascii', errors='replace')
        self.sessionController.log_info("%s audio encryption active using %s" % (sender.encryption.type, cipher_str))
        try:
            self.sessionController.encryption['audio']
        except KeyError:
            self.sessionController.encryption['audio'] = {}

        self.sessionController.encryption['audio']['type'] = sender.encryption.type

        if sender.encryption.type != 'ZRTP':
            return

        self.updateTootip()
        peer_name = self.stream.encryption.zrtp.peer_name if self.stream.encryption.zrtp.peer_name else None
        self.sessionController.log_info("ZRTP audio peer name is %s" % (peer_name or '<not set>'))
        self.sessionController.log_info("ZRTP audio peer is %s" % ('verified' if self.stream.encryption.zrtp.verified else 'not verified'))
        self.sessionController.encryption['audio']['verified'] = 'yes' if self.stream.encryption.zrtp.verified else 'no'

        #if peer_name:
        #    self.sessionController.updateDisplayName(peer_name)

    @objc.python_method
    def _NH_BlinkSessionChangedDisplayName(self, sender, data):
        self.sessionController.log_info('Display name updated')
        peer_name = self.sessionController.displayTitleShort
        self.updateSessionLabel(peer_name)

    @objc.python_method
    def _NH_RTPStreamDidNotEnableEncryption(self, sender, data):
        self.update_encryption_icon()
        self.sessionController.log_info(data.reason)
        self.updateTootip()

    @objc.python_method
    def _NH_RTPStreamZRTPReceivedSAS(self, sender, data):
        self.sessionController.log_info("ZRTP authentication string is %s" % data.sas)
        if not data.verified:
            NSSound.soundNamed_("zrtp-security-failed").play()
        else:
            self.show_zrtp_ok_status_countdown = 4
            NSSound.soundNamed_("zrtp-securemode").play()

        self.update_encryption_icon()

        # Send the SAS as a chat message if applicable
        handler = self.sessionController.streamHandlerOfType('chat')
        if handler is not None and handler.zrtp_sas_allowed:
            chat_stream = handler.stream
            if chat_stream.msrp:
                full_local_path = chat_stream.msrp.full_local_path
                full_remote_path = chat_stream.msrp.full_remote_path
                if all(len(path)==1 for path in (full_local_path, full_remote_path)):
                    chat_stream.send_message(data.sas, 'application/blink-zrtp-sas')

        self._do_smp_verification()

    @objc.python_method
    def _NH_RTPStreamZRTPVerifiedStateChanged(self, sender, data):
        try:
            self.sessionController.encryption['audio']
        except KeyError:
            self.sessionController.encryption['audio'] = {}
        self.sessionController.encryption['audio']['type'] = 'ZRTP'
        self.sessionController.encryption['audio']['verified'] = 'yes' if self.stream.encryption.zrtp.verified else 'no'
        self.update_encryption_icon()
        self._do_smp_verification()

    @objc.python_method
    def _do_smp_verification(self):
        chatStream = self.sessionController.streamHandlerOfType("chat")
        if chatStream and chatStream.status == STREAM_CONNECTED and chatStream.stream.encryption.active and not not chatStream.stream.encryption.verified:
            chatStream._do_smp_verification()

