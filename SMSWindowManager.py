# Copyright (C) 2009-2026 AG Projects. See LICENSE for details.
#

from AppKit import NSPrintOperation, NSApp, NSPortraitOrientation, NSFitPagination, NSOffState, NSOnState, NSControlTextDidChangeNotification, NSEventTrackingRunLoopMode, NSAlert, NSAlertFirstButtonReturn

from Foundation import (NSBundle,
                        NSImage,
                        NSLocalizedString,
                        NSMakeRect,
                        NSMakeSize,
                        NSNotFound,
                        NSRunLoop,
                        NSRunLoopCommonModes,
                        NSTimer,
                        NSObject,
                        NSColor,
                        NSPrintInfo,
                        NSTabViewItem,
                        NSNotificationCenter,
                        NSWindowController)

import datetime
import objc
import os
import re
import hashlib
import uuid

from collections import OrderedDict
import gzip
import pgpy
from pgpy.constants import PubKeyAlgorithm, KeyFlags, HashAlgorithm, SymmetricKeyAlgorithm, CompressionAlgorithm
import json
import socket
import threading
import time
from time import monotonic
import string
import random
import urllib
from http.client import RemoteDisconnected

from Crypto.Protocol.KDF import PBKDF2
from binascii import unhexlify, hexlify
from application.notification import IObserver, NotificationCenter, NotificationData
from application.python import Null
from application.system import makedirs
from zope.interface import implementer
from resources import ApplicationData

from sipsimple.configuration import DuplicateIDError
from sipsimple.addressbook import AddressbookManager, Contact, Group
from sipsimple.account import AccountManager, BonjourAccount, Account
from sipsimple.core import SIPURI, Message, FromHeader, ToHeader, RouteHeader, Route, Header
from sipsimple.lookup import DNSLookup, DNSLookupError
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.payloads import ParserError
from sipsimple.payloads.iscomposing import IsComposingMessage, IsComposingDocument
from sipsimple.payloads.imdn import IMDNDocument, DeliveryNotification, DisplayNotification
from sipsimple.streams.msrp.chat import CPIMPayload, CPIMParserError, ChatIdentity
from sipsimple.threading import run_in_thread, run_in_twisted_thread
from sipsimple.threading.green import run_in_green_thread, Command
from sipsimple.util import ISOTimestamp

from twisted.internet import reactor

from ChatViewController import MSG_STATE_SENT, MSG_STATE_DELIVERED, MSG_STATE_DISPLAYED, MSG_STATE_FAILED

import AddressbookNotify
import AddressbookOrigin
# Data import ships in the Blink target only. Without it an announcement is
# still recognised and swallowed; it just opens nothing.
DATA_EXPORT_CONTENT_TYPE = 'application/sylk-data-export'
try:
    import DataImport
    from DataImportPanel import DataImportController
except ImportError:
    DataImport = DataImportController = None
try:
    import DataExport
except ImportError:
    DataExport = None
from BlinkLogger import BlinkLogger
from KeyEscrow import (escrow_is_missing, install_keypair, read_escrow, restore_from_storage,
                       strip_contact_escrow, write_escrow, key_status_lines, reencrypt_escrow,
                       foreign_escrow, key_fingerprint, record_key_provenance, reconcile_decision)
from HistoryManager import ChatHistory, MESSAGES_BULK_DELETE_CONTENT_TYPE, bulk_delete_criteria, bulk_delete_label
import HistoryManager as _history_module
from SMSViewController import SMSViewController, is_file_transfer_notice, is_otr_wire_text, is_placeholder_uri, same_address


def bare_instance_id(value):
    """A neighbour's instance id in the one form everything files it under.

    settings.instance_id is a uuid4 URN -- "urn:uuid:<uuid>" -- and that is
    what travels in the TXT record and in the instance_id URI parameter. It
    is stored bare, because half the application strips the prefix and half
    does not, and a key that appears in two spellings is two conversations:
    one for the neighbour whose message arrived with the conversation open,
    another for the same neighbour when it was closed. Asked here so there
    is one answer.
    """
    text = str(value or '').strip()
    if text.lower().startswith('urn:uuid:'):
        text = text[9:]
    return text
from MessageHost import load_trace_tick, load_trace_bucket
from MessageBubbleView import PlaybackStopButton
from PlaybackMonitor import PLAYBACK_STATE_CHANGED, playback_monitor

# The toolbar is drawn at the small size, where an icon is 24 points.
STOP_KEY_SIZE = 24.0


def _describe_payload_value(value):
    """A payload field, shortened only where it would be a wall of numbers.

    Long arrays and base64 blobs are exactly the fields worth confirming
    the PRESENCE of -- a recording's peaks are hundreds of numbers and its
    spectrum tens of kilobytes -- so they report their size and a sample
    instead of their contents.
    """
    if isinstance(value, (list, tuple)):
        if len(value) > 8:
            return '[%d values: %s ...]' % (len(value),
                                            ', '.join(str(v) for v in value[:8]))
        return repr(list(value))
    if isinstance(value, dict):
        return '{%s}' % ', '.join('%s: %s' % (k, _describe_payload_value(v))
                                  for k, v in sorted(value.items()))
    if isinstance(value, str) and len(value) > 120:
        return '<%d chars: %s...>' % (len(value), value[:60])
    return repr(value)
from MessageHost import (FILE_TRANSFER_CONTENT_TYPE, FILE_TRANSFER_CONTENT_TYPES,
                         CALL_CONTENT_TYPE, call_record, call_summary,
                         dominant_media, this_device_id,
                         call_recording_metadata, file_transfer_envelope,
                         pgp_plaintext,
                         pgp_plaintext_bytes)
from SylkLocation import (LOCATION_CONTENT_TYPE, LEGACY_LOCATION_CONTENT_TYPE,
                          envelope_summary, is_notable_action,
                          bubble_id as location_bubble_id, location_payload,
                          merge_location_bodies, storable_envelope)
from FileTransferCache import FILE_TRANSFER_PATH, base_url_from_transfer
from AccountStorage import AccountStorage, STORAGE_CHANGED_CONTENT_TYPE
from util import active_account_uris, format_identity_to_string, run_in_gui_thread, call_later, canonical_pstn_uri, pstn_e164, message_from_the_past, is_conference_uri, is_lan_address

# Requests addressed to SylkServer, not to a person. The server answers each
# of them on its own content type -- a key lookup comes back as
# text/pgp-public-key, a conversation-read as application/sylk-conversation-read
# -- and those replies are handled further down. The requests themselves reach
# us only because the proxy delivers a copy to every registered contact of the
# account they are addressed to while SylkServer absorbs its own copy. There
# is nothing here for a client to do with one, and nothing for a user to see.
#
# application/sylk-api-token is deliberately absent: the server sends its
# reply under that same content type, and that reply carries our history token.
SERVER_API_REQUEST_CONTENT_TYPES = frozenset((
    'application/sylk-api-pgp-key-lookup',
    'application/sylk-api-message-remove',
    'application/sylk-api-conversation-read',
    'application/sylk-api-conversation-remove',
    'application/sylk-api-messages-bulk-delete',
))

unpad = lambda s: s[:-ord(s[len(s) - 1:])]


class JournalInterrupted(Exception):
    """Blink is quitting: stop downloading or applying the journal, keep what is cached."""


@implementer(IObserver)
class _MessageResult(object):
    """Hands the final code and reason of one SIP MESSAGE to a callback."""

    def __init__(self, callback):
        self.callback = callback
        self.reason = None

    def handle_notification(self, notification):
        if notification.name not in ('SIPMessageDidSucceed', 'SIPMessageDidFail'):
            return
        NotificationCenter().discard_observer(self, sender=notification.sender)
        code = getattr(notification.data, 'code', None)
        reason = getattr(notification.data, 'reason', None)
        if isinstance(reason, bytes):
            reason = reason.decode(errors='replace')
        self.callback(code, reason)


def pgp_messaging_possible(account):
    """PGP messaging works only for Bonjour and for accounts whose domain runs
    SylkServer: no key is generated, restored or escrowed, and no key status is
    logged, for any other account."""
    if account is None:
        return False
    if account is BonjourAccount():
        return True
    from SylkDiscovery import has_sylkserver
    return has_sylkserver(account)


def generate_pgp_keypair(account):
    """Generate a fresh 4096-bit RSA PGP key pair for the account and persist
    it to the keys directory, updating the account settings. Any existing key
    files for this account are overwritten. This is the single place PGP keys
    are created; it must only be called after the user has explicitly opted in
    via the generate-key modal — never automatically."""
    return install_pgp_keypair(account, new_pgp_keypair(account))


def new_pgp_keypair(account):
    """The slow part (seconds, for 4096-bit RSA): no file, no setting written,
    so it can run in a thread of its own."""
    private_key = pgpy.PGPKey.new(PubKeyAlgorithm.RSAEncryptOrSign, 4096)
    uid = pgpy.PGPUID.new(account.display_name, comment='Blink client', email=account.id)
    private_key.add_uid(uid, usage={KeyFlags.Sign, KeyFlags.EncryptCommunications, KeyFlags.EncryptStorage},
                             hashes=[HashAlgorithm.SHA512],
                             ciphers=[SymmetricKeyAlgorithm.AES256],
                             compression=[CompressionAlgorithm.Uncompressed])
    return private_key


def install_pgp_keypair(account, private_key):
    """Write a key made by new_pgp_keypair and point the account at it."""
    keys_path = ApplicationData.get('keys')
    makedirs(keys_path)

    private_key_path = "%s/%s.privkey" % (keys_path, account.id)
    with open(private_key_path, "wb+") as fd:
        fd.write(str(private_key).encode())
    BlinkLogger().log_info("My PGP private key saved to %s" % private_key_path)

    public_key_path = "%s/%s.pubkey" % (keys_path, account.id)
    with open(public_key_path, "wb+") as fd:
        fd.write(str(private_key.pubkey).encode())
    BlinkLogger().log_info("My PGP public key saved to %s" % public_key_path)

    account.sms.private_key = private_key_path
    account.sms.public_key = public_key_path
    account.sms.public_key_checksum = hashlib.sha1(str(private_key.pubkey).encode()).hexdigest()
    account.save()
    return private_key_path


@implementer(IObserver)
class SMSWindowController(NSWindowController):

    tabView = objc.IBOutlet()
    tabSwitcher = objc.IBOutlet()
    toolbar = objc.IBOutlet()
    encryptionMenu = objc.IBOutlet()
    encryptionIconMenuItem = objc.IBOutlet()

    def initWithOwner_(self, owner):
        self = objc.super(SMSWindowController, self).init()
        if self:
            self._owner = owner
            NSBundle.loadNibNamed_owner_("SMSSession", self)
            self.notification_center = NotificationCenter()
            self.notification_center.add_observer(self, name="BlinkShouldTerminate")
            self.notification_center.add_observer(self, name="ChatStreamOTREncryptionStateChanged")
            self.notification_center.add_observer(self, name="OTREncryptionDidStop")
            self.notification_center.add_observer(self, name="PGPEncryptionStateChanged")
            self.notification_center.add_observer(self, name="PGPPublicKeyReceived")
            # The stop button is the window's, not the conversation's: one
            # player serves the whole application, so a clip started in
            # another tab -- or another window -- is what it usually has to
            # stop, and only this tells it when there is one.
            self.notification_center.add_observer(self, name=PLAYBACK_STATE_CHANGED)

            self.unreadMessageCounts = {}
            self.updateStopPlaybackButton()

        return self

    @objc.python_method
    def selectedSessionController(self):
        activeTab = self.tabView.selectedTabViewItem()
        if activeTab:
            return activeTab.identifier()
        return None

    @property
    def titleLong(self):
        # Window title, so it is mangled here: nothing else reads it.
        from ContactMangler import mangled_name, mangled_text
        session = self.selectedSessionController()
        if session:
            display_name = mangled_name(session.display_name,
                                        uri=str(getattr(session, 'remote_uri', '') or ''))
            sip_address = '%s@%s' % (session.target_uri.user.decode(), session.target_uri.host.decode())

            if session.account is BonjourAccount():
                title = NSLocalizedString("Short Messages with %s", "Window Title") % display_name
                title = title + ' (Bonjour)'
            else:
                if display_name and display_name != sip_address:
                    title = NSLocalizedString("Short Messages with %s", "Window Title") % display_name +  " <%s>" % mangled_text(format_identity_to_string(session.target_uri))
                else:
                    title = NSLocalizedString("Short Messages with %s", "Window Title") %  mangled_text(format_identity_to_string(session.target_uri))
        else:
            title = NSLocalizedString("Short Messages", "Window Title")
        return title

    @objc.python_method
    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification.sender, notification.data)

    @objc.python_method
    def _NH_BlinkShouldTerminate(self, sender, data):
        if self.window():
            self.window().orderOut_(self)
        # An import holds the data_import thread in network calls; closing
        # the panel cancels it between items and stops its retries, so the
        # thread is free by the time the shutdown joins it.
        if self._dataImport is not None:
            try:
                self._dataImport.close()
            except Exception as e:
                BlinkLogger().log_error('Cannot close the data import: %s' % e)

    @objc.python_method
    def _NH_ChatStreamOTREncryptionStateChanged(self, sender, data):
        self.updateEncryptionWidgets()

    @objc.python_method
    def _NH_PGPEncryptionStateChanged(self, sender, data):
        self.updateEncryptionWidgets()

    @objc.python_method
    def _NH_PGPPublicKeyReceived(self, sender, data):
        self.updateEncryptionWidgets()

    @objc.python_method
    def _NH_OTREncryptionDidStop(self, sender, data):
        self.updateEncryptionWidgets()

    @objc.python_method
    def _NH_BlinkPlaybackStateChanged(self, sender, data):
        self.updateStopPlaybackButton()

    @objc.python_method
    def stopPlaybackToolbarItem(self):
        toolbar = getattr(self, 'toolbar', None)
        if toolbar is None:
            return None
        for item in toolbar.items():
            if item.itemIdentifier() == 'stopplayback':
                return item
        return None

    @objc.python_method
    def updateStopPlaybackButton(self):
        """Live only while something is playing.

        Left in place rather than taken out of the toolbar: an item put
        there by the nib can be removed but not put back without a toolbar
        delegate that vends it, and a button that comes and goes moves
        every other button in the row each time a clip starts.
        """
        item = self.stopPlaybackToolbarItem()
        if item is None:
            return
        button = item.view()
        if button is None:
            # The nib carries no picture for it: the key is drawn, and it
            # is the play key's twin -- the same blue disc, with a square
            # instead of a triangle -- so that the control which stops a
            # recording is visibly the control that started it.
            button = PlaybackStopButton.alloc().initWithFrame_(
                NSMakeRect(0, 0, STOP_KEY_SIZE, STOP_KEY_SIZE))
            button.setToolTip_(NSLocalizedString("Stop playing", "Tooltip"))
            button.setTarget_(self)
            button.setAction_('stopPlaybackClicked:')
            item.setView_(button)
            item.setMinSize_(NSMakeSize(STOP_KEY_SIZE, STOP_KEY_SIZE))
            item.setMaxSize_(NSMakeSize(STOP_KEY_SIZE, STOP_KEY_SIZE))
        playing = playback_monitor().is_playing()
        button.setEnabled_(playing)
        # An item carrying a view does not dim itself the way one carrying
        # an image does, so the key is faded by hand when there is nothing
        # for it to stop.
        button.setAlphaValue_(1.0 if playing else 0.35)
        item.setEnabled_(playing)

    @objc.IBAction
    def stopPlaybackClicked_(self, sender):
        """The drawn key. No session involved: what is playing may belong
        to a tab in another window entirely, and stopping it is the point.
        """
        playback_monitor().stop()

    def menuWillOpen_(self, menu):
        pass

    @objc.python_method
    def conversationBecameVisible(self, session):
        """The user is now looking at this conversation.

        Clears the contact-row unread badge as well as the tab badge: since
        an arriving message no longer creates a conversation, the contact
        badge is the only unread signal the user gets, and it has to go away
        the moment they actually read the messages.
        """
        if session is None:
            return
        try:
            manager = SMSWindowManager()
            if manager.clearUnreadMessages(manager.conversationKeyFor(session)):
                session.announce_conversation_read()
        except Exception as e:
            BlinkLogger().log_error('Cannot clear unread for %s: %s' % (session, e))

    def noteNewMessageForSession_(self, session):
        index = self.tabView.indexOfTabViewItemWithIdentifier_(session)

        if index == NSNotFound:
            return

        tabItem = self.tabView.tabViewItemAtIndex_(index)
        item = self.tabSwitcher.itemForTabViewItem_(tabItem)

        if not item:
            return

        count = self.unreadMessageCounts.get(session, 0)
        count = self.unreadMessageCounts[session] = count + 1

        if self.tabView.selectedTabViewItem() == tabItem:
            session = self.selectedSessionController()
            if self.window().isKeyWindow():
                item.setBadgeLabel_("")
                del self.unreadMessageCounts[session]
                session.not_read_queue_start()
                self.conversationBecameVisible(session)
            else:
                item.setBadgeLabel_(str(count))
        else:
            item.setBadgeLabel_(str(count))
            session.not_read_queue_stop()

    def noteNoMessageForSession_(self, session):
        print('noteNoMessageForSession_')
        index = self.tabView.indexOfTabViewItemWithIdentifier_(session)

        if index == NSNotFound:
            return

        tabItem = self.tabView.tabViewItemAtIndex_(index)
        item = self.tabSwitcher.itemForTabViewItem_(tabItem)

        if not item:
            return

        item.setBadgeLabel_("")
        try:
            del self.unreadMessageCounts[session]
        except KeyError:
            pass
        self.conversationBecameVisible(session)

    def noteView_isComposing_(self, smsview, flag):
        index = self.tabView.indexOfTabViewItemWithIdentifier_(smsview)
        if index == NSNotFound:
            return
        tabItem = self.tabView.tabViewItemAtIndex_(index)
        item = self.tabSwitcher.itemForTabViewItem_(tabItem)
        if item:
            item.setComposing_(flag)

    @objc.python_method
    def addViewer(self, viewer, focusTab=False):
        tabItem = NSTabViewItem.alloc().initWithIdentifier_(viewer)
        tabItem.setView_(viewer.getContentView())
        sip_address = '%s@%s' % (viewer.target_uri.user.decode(), viewer.target_uri.host.decode())
        if viewer.display_name and viewer.display_name != sip_address:
            tabItem.setLabel_("%s" % viewer.display_name)
        else:
            tabItem.setLabel_(format_identity_to_string(viewer.target_uri))
        self.tabSwitcher.addTabViewItem_(tabItem)
        if len(list(self.viewers)) == 1 or focusTab:
            self.tabSwitcher.selectLastTabViewItem_(None)
            self.window().makeFirstResponder_(viewer.chatViewController.inputText)

    def removeViewer_(self, viewer):
        i = self.tabView.indexOfTabViewItemWithIdentifier_(viewer)
        if i != NSNotFound:
            item = self.tabView.tabViewItemAtIndex_(i)
            self.tabSwitcher.removeTabViewItem_(item)

    @property
    def viewers(self):
        return (item.identifier() for item in self.tabView.tabViewItems())

    def close_(self, sender):
        selected = self.selectedSessionController()
        if selected in self.unreadMessageCounts:
            del self.unreadMessageCounts[selected]

        self.tabSwitcher.removeTabViewItem_(self.tabView.selectedTabViewItem())
        if self.tabView.numberOfTabViewItems() == 0:
            self.window().performClose_(None)

    def tabView_shouldCloseTabViewItem_(self, sender, item):
        if item.identifier() in self.unreadMessageCounts:
            del self.unreadMessageCounts[item.identifier()]
        return True

    def tabView_didSelectTabViewItem_(self, sender, item):
        self.window().setTitle_(self.titleLong)
        session = self.selectedSessionController()

        self.updateEncryptionWidgets(session)

        for viewer in self.viewers:
            if viewer != session:
                viewer.not_read_queue_stop()
            else:
                if self.window().isKeyWindow():
                    _item = self.tabSwitcher.itemForTabViewItem_(item)
                    _item.setBadgeLabel_("")
                    viewer.not_read_queue_start()
                    # announces the read, but only when there was something unread
                    self.conversationBecameVisible(viewer)

        try:
            del self.unreadMessageCounts[item.identifier()]
        except KeyError:
            pass
        else:
            self.noteNewMessageForSession_(item.identifier())

    def tabViewDidChangeNumberOfTabViewItems_(self, tabView):
        if tabView.numberOfTabViewItems() == 0:
            self.window().performClose_(None)

    def tabView_didDettachTabViewItem_atPosition_(self, tabView, item, pos):
        if tabView.numberOfTabViewItems() > 1:
            session = item.identifier()
            window = SMSWindowManager().dettachSMSViewer(session)
            if window:
                window.window().setFrameOrigin_(pos)

    def windowShouldClose_(self, sender):
        for item in self.tabView.tabViewItems().copy():
            self.tabSwitcher.removeTabViewItem_(item)
        if self in SMSWindowManager().windows:
            SMSWindowManager().windows.remove(self)
            self.notification_center.remove_observer(self, name="BlinkShouldTerminate")
        return True

    def windowDidResignKey_(self, notification):
        session = self.selectedSessionController()
        if session:
            session.not_read_queue_stop()

    def windowDidBecomeKey_(self, notification):
        session = self.selectedSessionController()
        if session:
            session.not_read_queue_start()
            self.conversationBecameVisible(session)

        # Cheap, and it is also what puts the stop symbol on the item: the
        # toolbar may still have been empty when the window was built.
        self.updateStopPlaybackButton()
    
        tabItem = self.tabView.selectedTabViewItem()

        if tabItem.identifier() in self.unreadMessageCounts:
            del self.unreadMessageCounts[tabItem.identifier()]

        item = self.tabSwitcher.itemForTabViewItem_(tabItem)
        item.setBadgeLabel_("")

    @objc.IBAction
    def requestPublicKey_(self, sender):
        session = self.selectedSessionController()
        if session:
            session.requestPublicKey()

    @objc.IBAction
    def sendMyPublicKey_(self, sender):
        session = self.selectedSessionController()
        if session:
            session.sendMyPublicKey(force=True)

    @objc.IBAction
    def toolbarButtonClicked_(self, sender):
        session = self.selectedSessionController()
        contactWindow = self._owner._owner
        if sender.itemIdentifier() == 'audio':
            contactWindow.startSessionWithTarget(format_identity_to_string(session.target_uri))
        elif sender.itemIdentifier() == 'video':
            contactWindow.startSessionWithTarget(format_identity_to_string(session.target_uri), media_type="video")
        elif sender.itemIdentifier() == 'smileys':
            chatViewController = self.selectedSessionController().chatViewController
            chatViewController.expandSmileys = not chatViewController.expandSmileys
            sender.setImage_(NSImage.imageNamed_("smiley_on" if chatViewController.expandSmileys else "smiley_off"))
            chatViewController.toggleSmileys(chatViewController.expandSmileys)
        elif sender.itemIdentifier() == 'stopplayback':
            # No session involved: what is playing may belong to a tab in
            # another window entirely, and stopping it is the point.
            playback_monitor().stop()
        elif sender.itemIdentifier() == 'history' and NSApp.delegate().history_enabled:
            contactWindow.showHistoryViewer_(None)
            contactWindow.historyViewer.filterByURIs((format_identity_to_string(session.target_uri),))

    @objc.IBAction
    def userClickedEncryptionMenu_(self, sender):
        # dispatch the click to the active session
        session = self.selectedSessionController()
        if session:
            session.userClickedEncryptionMenu_(sender)

    def menuWillOpen_(self, menu):
        if menu == self.encryptionMenu:
            settings = SIPSimpleSettings()
            item = menu.itemWithTag_(1)
            item.setHidden_(not settings.chat.enable_encryption)

            item = menu.itemWithTag_(2)
            item.setEnabled_(False)
            item.setState_(NSOffState)

            item = menu.itemWithTag_(4)
            item.setHidden_(True)

            item = menu.itemWithTag_(5)
            item.setHidden_(True)

            item = menu.itemWithTag_(6)
            item.setHidden_(True)

            item = menu.itemWithTag_(8)
            item.setHidden_(True)

            item = menu.itemWithTag_(9)
            item.setEnabled_(False)
            item.setHidden_(True)

            item = menu.itemWithTag_(10)
            item.setHidden_(True)

            selectedSession = self.selectedSessionController()
            if selectedSession:
                chat_stream = selectedSession.encryption
                display_name = selectedSession.display_name
                item = menu.itemWithTag_(1)
                if settings.chat.enable_encryption:
                    item.setHidden_(False)
                    item.setEnabled_(True)
                    item.setTitle_(NSLocalizedString("Activate OTR encryption for this session", "Menu item") if not chat_stream.active else NSLocalizedString("Deactivate OTR encryption for this session", "Menu item"))

                item = menu.itemWithTag_(11)
                item.setHidden_('@' not in selectedSession.remote_uri or selectedSession.account is BonjourAccount())
#                item.setRepresentedObject_({'account': selectedSession.account, 'recipient': selectedSession.remote_uri})

                item = menu.itemWithTag_(2)
                item.setHidden_(False)
                if chat_stream.active:
                    item.setTitle_(NSLocalizedString("My fingerprint is %s", "Menu item") % str(chat_stream.key_fingerprint))

                else:
                    item.setEnabled_(False)
                    item.setTitle_(NSLocalizedString("OTR encryption is disabled in Chat preferences", "Menu item"))

                if settings.chat.enable_encryption:
                    if chat_stream.peer_fingerprint:

                        item = menu.itemWithTag_(4)
                        item.setHidden_(False)
                        item.setEnabled_(False)

                        _t = NSLocalizedString("%s's fingerprint is ", "Menu item") % display_name
                        item.setTitle_( "%s %s" % (_t, chat_stream.peer_fingerprint))
                        
                        item = menu.itemWithTag_(5)
                        item.setHidden_(False)
                        item.setState_(NSOnState if chat_stream.verified else NSOffState)

                        item = menu.itemWithTag_(6)
                        item.setEnabled_(True)
                        item.setHidden_(False)
                        item.setTitle_(NSLocalizedString("Validate the identity of %s" % display_name, "Menu item"))

                if selectedSession.pgp_encrypted:
                    item = menu.itemWithTag_(8)
                    item.setHidden_(False)

                    item = menu.itemWithTag_(9)
                    item.setEnabled_(True)
                    item.setHidden_(False)

                    item = menu.itemWithTag_(10)
                    item.setHidden_(False)

    @objc.python_method
    def updateEncryptionWidgets(self, selectedSession=None):
        if selectedSession is None:
            selectedSession = self.selectedSessionController()

        if selectedSession and selectedSession.started:
            if selectedSession.encryption.active:
                if selectedSession.encryption.verified:
                    self.encryptionIconMenuItem.setImage_(NSImage.imageNamed_("locked-green"))
                else:
                    self.encryptionIconMenuItem.setImage_(NSImage.imageNamed_("locked-red"))
            elif selectedSession.pgp_encrypted:
                self.encryptionIconMenuItem.setImage_(NSImage.imageNamed_("locked-green"))
            else:
                self.encryptionIconMenuItem.setImage_(NSImage.imageNamed_("unlocked-darkgray"))
        elif selectedSession and selectedSession.pgp_encrypted:
            self.encryptionIconMenuItem.setImage_(NSImage.imageNamed_("locked-green"))
        else:
            self.encryptionIconMenuItem.setImage_(NSImage.imageNamed_("unlocked-darkgray"))


    @objc.IBAction
    def printDocument_(self, sender):
        printInfo = NSPrintInfo.sharedPrintInfo()
        printInfo.setTopMargin_(30)
        printInfo.setBottomMargin_(30)
        printInfo.setLeftMargin_(10)
        printInfo.setRightMargin_(10)
        printInfo.setOrientation_(NSPortraitOrientation)
        printInfo.setHorizontallyCentered_(True)
        printInfo.setVerticallyCentered_(False)
        printInfo.setHorizontalPagination_(NSFitPagination)
        printInfo.setVerticalPagination_(NSFitPagination)
        NSPrintInfo.setSharedPrintInfo_(printInfo)

        # the message list itself, not the scroll view around it, so the whole
        # conversation paginates rather than just the visible page
        NSPrintOperation.printOperationWithView_(
            self.selectedSessionController().chatViewController.messageListView).runOperation()

SMSWindowManagerInstance = None

def SMSWindowManager():
    global SMSWindowManagerInstance
    if SMSWindowManagerInstance is None:
        SMSWindowManagerInstance = SMSWindowManagerClass.alloc().init()
    return SMSWindowManagerInstance


@implementer(IObserver)
class SMSWindowManagerClass(NSObject):

    #__metaclass__ = Singleton

    windows = []
    # viewer -> host. A host is anything implementing the protocol in
    # MessageHost.py: an SMSWindowController today, a MessagePaneController
    # once the drawer lands. Treated as a cache; windowForViewer falls back
    # to scanning self.windows and repopulates on a miss.
    viewer_hosts = {}
    heartbeat_timer = None
    # True while a cached journal is being applied in bulk. Journal apply must
    # not spin up conversation viewers: each one loads a nib, re-imports the
    # PGP keys from disc, queries history and renders a page of bubbles on the
    # GUI thread -- 14 of them during one sync is what made the app unusable.
    # Messages still reach any viewer the user already has open.
    # Per thread (the threads applying a journal in bulk): the background import
    # of the older history runs alongside the normal sync and the GUI, and what
    # they do must not be batched for it.
    _journal_bulk_threads = set()
    # Set when the application is ending: the journal download and apply stop
    # at the next page or entry and leave the cached pages for the next start.
    quitting = False
    # Present in journal/<account>/ while a first sync is in progress. A first
    # sync interrupted by quitting is continued as a first sync after a
    # restart, although the cursor has moved by then. Removed only once every
    # page was downloaded and applied.
    FIRST_SYNC_MARKER = 'first-sync.marker'
    # A page that raised this many times is moved to journal/<account>/failed
    MAX_JOURNAL_PAGE_ATTEMPTS = 3
    # canonical remote uri -> unread count. The only place unread lives now
    # that an arriving message no longer creates a conversation.
    unread_counts = {}
    # canonical remote uri -> the id of the account that last carried a
    # message to or from that person. Which account a conversation uses is
    # not a preference set once and kept: it is whichever one the two of
    # them are actually talking over, and the last message is what says so.
    message_accounts = {}
    # canonical remote uri -> when a typing state stops being believable,
    # as a monotonic deadline. Only used for conversations nobody has
    # opened: an open one is timed out by its own viewer.
    composing_deadlines = {}
    # canonical remote uri -> True while the remote party is typing. Lives
    # here rather than on the viewer because the contact row has to show it
    # for conversations nobody has opened yet, and those have no viewer and
    # no host. Nothing is ever stored: is-composing is a state with an
    # expiry, not a message.
    composing_states = {}
    # canonical remote uri -> when a location-sharing state stops being
    # believable, as a monotonic deadline. A share announces both its
    # start and its stop, but the stop is the one that can go missing --
    # the phone loses the network, the app is killed, the battery goes --
    # so the state is held on a lease that every tick of the share renews
    # rather than on the promise that a teardown will arrive.
    location_sharing_deadlines = {}
    # canonical remote uri -> True while the remote party is sharing their
    # location with us. Lives here for the reason the typing state does:
    # the contact row has to show it for a conversation nobody has opened,
    # and those have no viewer. Nothing is ever stored -- a share is a
    # state with an expiry, and the map bubbles are its record.
    location_sharing_states = {}
    # A one-shot is a single pin, not a share: nothing follows it and
    # nothing will ever say it stopped. The row acknowledges it for about
    # as long as it takes to notice, then lets it go.
    LOCATION_SHARING_ONE_SHOT_SECONDS = 5
    # How long a live share is believed without hearing from it again.
    # Generous next to the tick rate of a moving share, because the cost
    # of being late here is a row that says someone is sharing for a few
    # minutes after they stopped, and the cost of being early is an
    # indicator that blinks out under a share that is still running.
    LOCATION_SHARING_IDLE_SECONDS = 300
    # canonical remote uri -> naive UTC datetime of the newest message we
    # know about. Seeded once from history, kept current by every path that
    # stores a message. The Messages group is ordered by this.
    last_message_times = {}
    # Same, for audio calls: canonical remote uri -> naive UTC datetime of the
    # newest call row. Kept separate from last_message_times on purpose --
    # last_message_times is MESSAGES only (see ChatHistory.last_message_times),
    # so a call must not move a conversation up the Messages group, and a
    # message must not move a contact up the Calls group.
    last_call_times = {}
    # canonical remote uri -> (naive UTC datetime, text): the newest thing
    # somebody TYPED in the conversation, quoted on its row in the Messages
    # group the way mobile's contact list does. Seeded from history after
    # the message times, refreshed per conversation whenever one of its
    # messages is stored or removed. See conversation_preview for what
    # counts.
    message_previews = {}
    # Addresses whose preview went stale during a journal apply, refreshed
    # together when it ends instead of one query per message.
    _previews_stale_during_bulk = set()
    # contact id -> (canonical uri, newest message time known across that
    # contact's addresses when it was picked): the address chosen in the
    # conversation header. Held for the session only. It stands until any
    # of the contact's addresses carries a newer message, after which the
    # last-used rule in messageURIForContact decides again -- a pick is
    # "talk to them over this one", not a setting that outlives the talk.
    message_target_picks = {}
    _order_changed_during_bulk = False
    _unread_changed_during_bulk = set()
    # Resolved SIP routes, shared by every conversation. Keyed by the actual
    # inputs of the lookup, so an account using an outbound proxy (or talking
    # to its own domain) collapses to ONE entry for all its contacts, and
    # other domains collapse to one entry per domain.
    #
    # Deliberately never expires on time: a route stays until a send over it
    # fails. Settings changes need no invalidation either -- tls_name, the
    # proxy and the transport list are all part of the key, so changing one
    # simply produces a different entry.
    route_cache = {}
    # Ids of the messages already taken in, oldest first. A message can
    # arrive twice for two unrelated reasons -- the transport retransmitting
    # the request when its answer went missing, and the sender giving up on
    # that and sending the message again under a new transaction -- and the
    # two look nothing alike on the wire: the first repeats the Call-Id, the
    # second repeats only the CPIM Message-ID. Both are asked of this ring.
    #
    # Bounded, because a client left running for weeks would otherwise
    # remember every message it has ever been handed. Ordered, so what is
    # dropped when it is full is the oldest id rather than an arbitrary one.
    seen_message_ids = OrderedDict()
    MAX_SEEN_MESSAGE_IDS = 10000
    import_key_window = None
    export_key_window = None
    syncConversationsInProgress = {}
    pendingSaveMessage = {}
    # the last figure the progress line printed, so an unchanged gauge
    # stays quiet instead of reprinting itself on every unrelated save
    _pending_save_logged = None
    new_contacts = set()
    # The Messages group was made this run (none existed: e.g. a profile whose other devices never
    # made one) or found empty once the addressbook was in: it holds nobody's decision to undo, so
    # for the rest of the run history files the existing contacts of its conversations into it too
    # (none in Deleted or Blocked). As Blink Qt does.
    messages_group_takes_existing = False
    private_keys = {}
    # Decoded location payloads, keyed by the body they came from. Each
    # journal entry is decoded by two or three callers; only the first pays
    # for the decrypt. Small on purpose -- it exists to collapse repeats
    # within one entry, not to hold a page.
    LOCATION_CACHE_SIZE = 32
    _location_payload_cache = OrderedDict()
    # Accounts whose addressbook has been fetched, those that have adopted
    # an escrowed key, and the escrow each one last failed to open -- see
    # restorePrivateKeyFromStorage.
    key_escrow_checked = set()
    key_restore_done = set()
    key_restore_failed = {}
    # Last reason a journal sync was skipped, per account, so a standing
    # reason is stated once instead of on every registration refresh.
    sync_skip_logged = {}
    # Last file transfer URL derived per account, so the guess is stated
    # when it changes rather than once per transfer.
    transfer_url_logged = {}
    # Accounts whose missing escrow has been repaired this session, so a
    # write that keeps failing is attempted once rather than per reload.
    escrow_repaired = set()
    # The escrow is encrypted with the account password. When the password
    # changes it is encrypted again, but only with a password the server has
    # accepted (a registration succeeded with it): a typo must never lock it.
    accepted_passwords = {}     # account id -> password a registration last succeeded with
    password_changed = set()    # accounts whose new password the server has not accepted yet
    password_checked = {}       # account id -> escrow and password last checked
    # Accounts whose key was imported from another device and not yet
    # compared with the escrow (the account storage may not have answered yet).
    key_imported_pending = set()
    key_reconciled = set()          # (account id, local fingerprint, escrow fingerprint) settled in this run
    generate_prompt_deferred = {}
    # What the server says about our own public key, per account:
    # 'unknown', 'asked', 'present', 'absent' or 'failed' (see lookupOwnServerKey)
    server_key_state = {}
    server_key_reason = {}
    server_public_key = {}          # the key the server sent back, armored
    pgp_support_logged = {}         # account id: the support line last logged
    key_status_logged = {}          # account id: the status lines last logged
    OWN_KEY_LOOKUP_TIMEOUT = 40
    # Key generation: offered (silently or with a prompt) only once the
    # account storage has said whether it keeps an escrow of the account's key,
    # and the server has answered whether it holds a public key for it.
    key_question_waiters = {}       # account id: [callbacks] until both are known
    key_storage_wait_over = set()   # accounts whose account storage did not answer in KEY_STORAGE_WAIT
    key_storage_waiting = set()     # accounts whose escrow pass waits for the account storage (KeyStorage)
    escrow_stripped = set()         # accounts whose old escrow on the own contact was cleared in this run
    KEY_STORAGE_WAIT = 15
    KEY_STORAGE_TOKEN_WAIT = 60     # how long in all the key question waits for the API token of a fresh profile
    key_storage_token_waits = {}    # account id -> seconds waited for the API token
    registered_accounts = set()     # accounts that registered at least once in this run
    key_generation_declined = set() # declined in this run: not asked again until restart
    key_generation_running = set()
    # The enabled accounts as of the last time anything was reloaded for
    # them, or None before the first look. Enabling an account announces
    # itself twice -- the setting changes and the account then activates --
    # and a conversation that reloads its whole transcript twice for one
    # click is the thing this remembers to avoid.
    # Conversations that exist without being on screen. Reopened at launch
    # to retry messages that never went out, they have no host -- nothing is
    # displaying them -- and allViewers only knows about viewers a window or
    # the pane is holding, so without this the heartbeat would never reach
    # them and the retry they were reopened for would never happen.
    background_viewers = []
    _active_account_uris = None
    # False until accountsDidChange has looked once. A separate flag rather
    # than testing _active_account_uris for None, because None is also a
    # real value there: it is what an unreadable account list leaves behind.
    _active_accounts_seen = False

    def init(self):
        self = objc.super(SMSWindowManagerClass, self).init()
        if self:
            self.notification_center = NotificationCenter()
            self.notification_center.add_observer(self, name="SIPEngineGotMessage")
            self.notification_center.add_observer(self, name="SIPAccountDidActivate")
            self.notification_center.add_observer(self, name="SIPApplicationWillEnd")
            self.notification_center.add_observer(self, name="SIPAccountDidDeactivate")
            self.notification_center.add_observer(self, name="BlinkFileTransferDidEnd")
            self.notification_center.add_observer(self, name="CFGSettingsObjectDidChange")
            self.notification_center.add_observer(self, name="SIPAccountRegistrationDidSucceed")
            self.notification_center.add_observer(self, name="MessageSaved")
            self.notification_center.add_observer(self, name="XCAPManagerDidReloadData")
            self.notification_center.add_observer(self, name="BlinkKeyStorageDidChange")
            self.notification_center.add_observer(self, name="SylkServerConfigurationDidChange")
            self.notification_center.add_observer(self, name="BlinkMessagesDidDecryptInBackground")
            # application/sylk-addressbook-update: every local write to the
            # server addressbook, so one tick per burst can tell our other
            # devices to refetch it. NOTE the two group-member notifications
            # are spelled "XCAPManage..." in sipsimple, not "XCAPManager..." --
            # observing the corrected spelling silently observes nothing.
            for _xcap_notification in ('XCAPManagerDidAddContact',
                                       'XCAPManagerDidUpdateContact',
                                       'XCAPManagerDidRemoveContact',
                                       'XCAPManagerDidAddGroup',
                                       'XCAPManagerDidUpdateGroup',
                                       'XCAPManagerDidRemoveGroup',
                                       'XCAPManageDidAddGroupMember',
                                       'XCAPManageDidRemoveGroupMember',
                                       'XCAPManagerDidChangeState',
                                       # Not writes themselves: they carry WHAT
                                       # changed, which the XCAP notifications
                                       # above do not, for the tick's log.
                                       'AddressbookContactDidChange',
                                       'AddressbookGroupDidChange'):
                self.notification_center.add_observer(self, name=_xcap_notification)
            self.keys_path = ApplicationData.get('keys')
            makedirs(self.keys_path)
            self.history = ChatHistory()
            self.history.fail_unfinished_transfers()

            # The heartbeat lives on the manager rather than on a window so
            # that every live conversation keeps retrying failed messages and
            # re-resolving routes, whether or not a window is hosting it.
            self.heartbeat_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(10.0, self, "heartbeatTimer:", None, True)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.heartbeat_timer, NSRunLoopCommonModes)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.heartbeat_timer, NSEventTrackingRunLoopMode)

            from MessageHost import describe_configuration
            BlinkLogger().log_info("Message UI model: %s" % describe_configuration())

            # Order the Messages group by recency from the first draw,
            # rather than alphabetically until the first message arrives,
            # and put back the badges for whatever was left unread.
            self.loadLastMessageTimes()
            self.loadLastCallTimes()
            self.loadUnreadCounts()
            # Which conversations are currently hidden, so the first
            # message that arrives for one of them can bring it back.
            self.loadDeletedConversations()

        return self

    @objc.python_method
    def _journalBulkBegin(self):
        self._journal_bulk_threads.add(threading.get_ident())

    @objc.python_method
    def _journalBulkEnd(self):
        self._journal_bulk_threads.discard(threading.get_ident())

    @objc.python_method
    def _inJournalBulk(self):
        """Whether the calling thread is applying a journal in bulk."""
        return threading.get_ident() in self._journal_bulk_threads

    def heartbeatTimer_(self, timer):
        # Guarded per viewer. One conversation raising used to end the whole
        # tick: every viewer after it in the iteration lost its heartbeat,
        # and with it the only thing that resends a message stranded by a
        # failed route.
        for viewer in list(self.allViewers()):
            try:
                viewer.heartbeat()
            except Exception as e:
                BlinkLogger().log_error('Heartbeat failed for %s: %s' % (viewer.remote_uri, e))

    @objc.python_method
    def allViewers(self):
        """Every live viewer, whatever is hosting it.

        Also prunes viewer_hosts: a closed window is removed from self.windows
        (windowShouldClose_) and drops its tab items, so its viewers must not
        keep receiving heartbeats.
        """
        seen = set()
        for window in list(self.windows):
            for viewer in window.viewers:
                if viewer not in seen:
                    seen.add(viewer)
                    yield viewer
        for viewer, host in list(self.viewer_hosts.items()):
            if viewer in seen:
                continue
            if host is None or not self._hostHasViewer(host, viewer):
                self.viewer_hosts.pop(viewer, None)
                continue
            seen.add(viewer)
            yield viewer
        for viewer in list(self.background_viewers):
            # Dropped as soon as something is showing it: from then on it is
            # an ordinary viewer and the loops above find it. `seen` already
            # covers this for one pass; removing it keeps the list from
            # growing for the life of the application.
            if viewer in seen or self.windowForViewer(viewer) is not None:
                self._forgetBackgroundViewer(viewer)
                continue
            seen.add(viewer)
            yield viewer

    @objc.python_method
    def retainViewerInBackground(self, viewer):
        """Keep a conversation running without putting it on screen.

        For messages waiting to be sent to somebody who was not reachable
        when they were written. The conversation has to exist for them to be
        retried at all -- the heartbeat and the route lookup both live on
        the viewer -- but existing is not a reason to interrupt the user
        with a window.
        """
        if viewer is None or viewer in self.background_viewers:
            return
        if self.windowForViewer(viewer) is not None:
            return                      # already being shown by somebody
        self.background_viewers.append(viewer)

    @objc.python_method
    def _forgetBackgroundViewer(self, viewer):
        try:
            self.background_viewers.remove(viewer)
        except ValueError:
            pass

    # ===== application/sylk-addressbook-update =============================
    #
    # After WE change the server addressbook, one message to our own account
    # tells every other device to refetch it; when another device tells US, we
    # refetch. The tick carries no contact data -- XCAP is the source of truth
    # and the message only says where to look. Never journalled, never stored,
    # never rendered. Spec: sylk-mobile docs/messages/sylk-addressbook-update.md
    #
    # Per account, because a manager runs per account and one account's burst
    # says nothing about another's.
    _ab_notify = {}

    # Set while a reload-driven repair is running, for EVERY account. A clock
    # cannot do this job: the repairs do not all live here (ContactListModel
    # defers calls_group_startup_check -> repair_contact_addresses by its own
    # XCAP_SETTLE_DELAY), and a timed window gets it wrong in both directions --
    # it drops a user's edit that happens to land inside it, and it lets a
    # repair through on whichever account's window has already expired. Seen on
    # 2026-09-08: one repair pass rewrote four contacts and announced exactly
    # one of them, on one of two accounts, purely on timer alignment.
    #
    # A counter, not a flag: reloads for two accounts overlap.
    _ab_notify_suppress_all = [0]

    # When each account's XCAP manager first started, so the lifecycle lines can
    # say how long the addressbook took rather than only when it arrived.
    _ab_lifecycle_started = {}

    # Addressbook object id -> (when, 'what changed'), from the Addressbook*DidChange
    # notifications. sipsimple posts those right after the XCAP write they caused,
    # and the XCAP notification alone cannot say which attribute moved.
    _ab_last_modified = {}
    AB_REASONS_CAP = 100

    @objc.python_method
    def suppressAddressbookNotifications(self):
        """Announce nothing until resumed -- for every account.

        Wrapped around work that is this device catching up with the document
        it has just been handed. Every other device reaches the same place from
        the same document on its own load, so announcing it would mean device
        A's repair wakes device B, whose repair writes back, which wakes A.
        """
        self._ab_notify_suppress_all[0] += 1

    @objc.python_method
    def resumeAddressbookNotifications(self):
        if self._ab_notify_suppress_all[0] > 0:
            self._ab_notify_suppress_all[0] -= 1

    @objc.python_method
    def _abNotifyState(self, account):
        key = str(account.id)
        state = self._ab_notify.get(key)
        if state is None:
            state = {'throttle': AddressbookNotify.SendThrottle(),
                     'scheduler': AddressbookNotify.FetchScheduler(),
                     'send_armed': False,
                     'fetch_armed': False,
                     'contacts': set(),
                     # What the pending tick is about, for the log: one entry
                     # per (op, kind, id, member), in the order they happened.
                     'reasons': [],
                     'groups': set(),
                     'full': False,
                     'awaiting_reload': False,
                     'retried': False,
                     'announced_ready': False}
            self._ab_notify[key] = state
        return state

    @objc.python_method
    def _abManagerSettled(self, manager):
        """Is anything of ours still on its way to the server?

        Both directions ask this. We must not announce a change the server has
        not taken yet, and we must not apply a fetched document on top of our
        own unflushed journal -- that is how an update ends up re-pushing rows
        we were half way through replacing.
        """
        try:
            return manager.state == 'insync' and not manager.journal
        except AttributeError:
            return True

    @objc.python_method
    def _abAccountForManager(self, manager):
        account = getattr(manager, 'account', None)
        return account if account is not None and not isinstance(account, BonjourAccount) else None

    @objc.python_method
    def _abNoteXCAPChange(self, manager, kind, id, op=None, data=None):
        if self._ab_notify_suppress_all[0]:
            return          # a repair, not an edit -- see suppressAddressbookNotifications
        # Copying a fetched document into this account, decided by sipsimple
        # at the moment the write was made (data.remote, python3-sipsimple
        # xcap.is_applying_remote_document). This handler runs on the GUI
        # thread after the notification was queued, by which time the
        # applying_remote_data counter below has usually gone back to zero:
        # the copies of 2026-09-17 09:11:43 were announced to every device
        # for exactly that reason. The counter stays as the fallback for a
        # sipsimple that does not tag its notifications yet.
        if getattr(data, 'remote', False):
            return
        # Nor is copying a document we just fetched. Applying ONE account's
        # addressbook writes the same contacts into every OTHER account's xcap
        # manager (sipsimple addressbook.py, the propagation loop in
        # _internal_save), through the same mutators a user edit goes through
        # -- so without this every reload announced the whole document to every
        # device, on both accounts, twice per launch. Which is the loop: their
        # apply becomes our announcement becomes their fetch.
        try:
            from sipsimple.addressbook import AddressbookManager
            if getattr(AddressbookManager(), 'applying_remote_data', 0):
                return
        except Exception:
            pass            # an older sipsimple without the counter: as before
        account = self._abAccountForManager(manager)
        if account is None:
            return
        state = self._abNotifyState(account)
        if not state['throttle'].note(kind, id):
            return          # suppressed: we are applying what the server told us
        try:
            self._abNoteReason(state, kind, id, op, data)
        except Exception as e:
            BlinkLogger().log_debug('[ab] [notify] cannot describe a change: %s' % e)
        self._abArmNotify(manager)

    @staticmethod
    def _abDescribeContact(contact):
        if contact is None:
            return '?'
        uris = []
        try:
            for item in (getattr(contact, 'uris', None) or []):
                uri = getattr(item, 'uri', None) or item
                if uri:
                    uris.append(str(uri))
        except Exception:
            pass
        return '%s %r%s' % (getattr(contact, 'id', None), getattr(contact, 'name', None),
                            (' <%s>' % ', '.join(uris[:3]) + (' +%d' % (len(uris) - 3) if len(uris) > 3 else ''))
                            if uris else '')

    @staticmethod
    def _abDescribeGroup(group):
        if group is None:
            return '?'
        try:
            members = len(getattr(group, 'contacts', None) or [])
        except Exception:
            members = '?'
        return '%s %r (%s member(s))' % (getattr(group, 'id', None), getattr(group, 'name', None), members)

    @objc.python_method
    def _abNoteReason(self, state, kind, id, op, data):
        member = None
        if kind == 'group':
            subject = self._abDescribeGroup(getattr(data, 'group', None))
            if op in ('add-member', 'remove-member'):
                member = getattr(getattr(data, 'contact', None), 'id', None)
                subject = '%s, member %s' % (subject, self._abDescribeContact(getattr(data, 'contact', None)))
        else:
            subject = self._abDescribeContact(getattr(data, 'contact', None))
        key = (op, kind, str(id), member)
        reasons = state['reasons']
        if any(entry[0] == key for entry in reasons):
            return
        if len(reasons) >= self.AB_REASONS_CAP:
            return
        reasons.append((key, time.time(), subject))

    @objc.python_method
    def _abLogReasons(self, account, state):
        reasons, state['reasons'] = state['reasons'], []
        if not reasons:
            BlinkLogger().log_info('[ab] [notify]   (no recorded writes -- ids only)')
            return
        for (op, kind, id, member), when, subject in reasons:
            line = '[ab] [notify]   %s %s %s at %s' % (op or 'change', kind, subject,
                                                     time.strftime('%H:%M:%S', time.localtime(when)))
            changed = self._ab_last_modified.get(str(id))
            if changed is not None and abs(changed[0] - when) < 5.0:
                line += ' -- modified: %s' % changed[1]
            BlinkLogger().log_info(line)
        if len(reasons) >= self.AB_REASONS_CAP:
            BlinkLogger().log_info('[ab] [notify]   ... more not listed (cap %d)' % self.AB_REASONS_CAP)

    @staticmethod
    def _abDescribeModified(modified):
        parts = []
        for name in sorted(modified or {}):
            value = modified[name]
            try:
                if hasattr(value, 'added') and hasattr(value, 'removed'):
                    def ids(items):
                        return ','.join(str(getattr(item, 'id', item)) for item in list(items)[:5])
                    text = '%s +%d[%s] -%d[%s]' % (name, len(value.added), ids(value.added),
                                                   len(value.removed), ids(value.removed))
                elif hasattr(value, 'old') and hasattr(value, 'new'):
                    old, new = repr(value.old), repr(value.new)
                    text = '%s %s -> %s' % (name, old[:80], new[:80])
                else:
                    text = name
            except Exception:
                text = name
            parts.append(text)
        return '; '.join(parts) or '(nothing)'

    @objc.python_method
    def _abRecordModified(self, sender, data):
        try:
            self._ab_last_modified[str(getattr(sender, 'id', ''))] = (
                time.time(), self._abDescribeModified(getattr(data, 'modified', None)))
            if len(self._ab_last_modified) > 500:
                oldest = sorted(self._ab_last_modified.items(), key=lambda item: item[1][0])[:250]
                for key, _ in oldest:
                    self._ab_last_modified.pop(key, None)
        except Exception as e:
            BlinkLogger().log_debug('[ab] [notify] cannot record what changed: %s' % e)

    @objc.python_method
    def _NH_AddressbookContactDidChange(self, sender, data):
        self._abRecordModified(sender, data)

    @objc.python_method
    def _NH_AddressbookGroupDidChange(self, sender, data):
        self._abRecordModified(sender, data)
        try:
            from HistoryManager import _blocked_group
            blocked = _blocked_group()
        except Exception:
            blocked = None
        if blocked is not None and sender.id == blocked.id and 'contacts' in data.modified:
            self.releasePresenceBlock(list(data.modified['contacts'].removed))

    @objc.python_method
    def releasePresenceBlock(self, contacts):
        """Contacts taken out of Blocked, here or on another device: the presence block goes too.

        Their presence policy back to allow and subscribed to again (not while in Deleted), and the
        Policy entries blocking their addresses removed. Blink Qt heals the two lists at start by
        adding blocks, so a presence block left behind would block them again.
        """
        from HistoryManager import _blocked_group
        from ContactListModel import DELETED_GROUP_ID
        manager = AddressbookManager()
        blocked = _blocked_group()
        blocked_ids = set(member.id for member in blocked.contacts) if blocked is not None else set()
        deleted = self._conversationGroup(DELETED_GROUP_ID, create=False)
        deleted_ids = set(member.id for member in deleted.contacts) if deleted is not None else set()
        contacts = [contact for contact in contacts if manager.has_contact(contact.id) and contact.id not in blocked_ids]
        if not contacts:
            return
        addresses = set(self._canonical_uri(str(uri.uri)) for contact in contacts for uri in contact.uris)
        addresses.discard('')
        addresses.discard(None)
        policies = [policy for policy in manager.get_policies()
                    if policy.presence.policy == 'block' and self._canonical_uri(str(policy.uri)) in addresses]
        changed = [contact for contact in contacts
                   if contact.presence.policy == 'block' or (not contact.presence.subscribe and contact.id not in deleted_ids)]
        if not changed and not policies:
            return
        try:
            with manager.transaction():
                for contact in changed:
                    contact.presence.policy = 'allow'
                    if contact.id not in deleted_ids:
                        contact.presence.subscribe = True
                    contact.save()
                    BlinkLogger().log_info('[presence] %s left Blocked: allowed to see our presence%s'
                                           % (contact.name or contact.id, '' if contact.id in deleted_ids else ', subscribed to'))
                for policy in policies:
                    BlinkLogger().log_info('[presence] %s left Blocked: its presence block removed' % policy.uri)
                    policy.delete()
        except Exception as e:
            BlinkLogger().log_error('[presence] Cannot release the presence block: %s' % e)

    @objc.python_method
    def _abArmNotify(self, manager):
        account = self._abAccountForManager(manager)
        if account is None:
            return
        state = self._abNotifyState(account)
        if state['send_armed'] or not state['throttle'].pending:
            return
        delay = state['throttle'].delay()
        if delay is None:
            return
        state['send_armed'] = True
        # call_later has no handle to cancel, so nothing here ever cancels: an
        # early wakeup finds the burst not due yet, sends nothing, and re-arms
        # with the new delay. Every path stays correct as long as an armed
        # timer fires exactly once, which the send_armed flag guarantees.
        call_later(max(delay, 0.1), self._abFlushNotify, manager)

    @objc.python_method
    def _abFlushNotify(self, manager):
        account = self._abAccountForManager(manager)
        if account is None:
            return
        state = self._abNotifyState(account)
        state['send_armed'] = False
        tick = state['throttle'].take(self._abManagerSettled(manager))
        if tick is None:
            # Not due, not settled, or the fuse is blown. The ids are still
            # held, so nothing is lost -- it is only late. A blown fuse is
            # polled slowly: by definition it takes five minutes to drain.
            delay = state['throttle'].delay()
            if delay is not None:
                state['send_armed'] = True
                call_later(max(delay, 30.0 if state['throttle'].fuse_blown else 1.0),
                           self._abFlushNotify, manager)
            return
        contact_ids, group_ids, truncated = tick
        settings = SIPSimpleSettings()
        content = AddressbookNotify.build_tick(settings.instance_id, contact_ids, group_ids, truncated)
        BlinkLogger().log_info('[ab] [notify] Addressbook changed, telling the other devices of %s: '
                               '%d contact(s), %d group(s)%s'
                               % (account.id, len(contact_ids), len(group_ids),
                                  ' (truncated)' if truncated else ''))
        self._abLogReasons(account, state)
        # X-Sylk-Skip-Journal: the server must not store this. An offline device
        # does not need a stale "refetch" replayed at it -- it refetches the
        # addressbook when it registers anyway. sip_handlers.py checks for the
        # header's PRESENCE, and sends 'yes' when it sets it itself.
        self.sendMessage(account, content, AddressbookNotify.CONTENT_TYPE,
                         extra_headers=[Header(AddressbookNotify.SKIP_JOURNAL_HEADER, 'yes')])
        self._abArmNotify(manager)

    @objc.python_method
    def handleCallRecord(self, account, content, sender_uri=None, metadata=None):
        """A call detail record from one of our own devices.

        The device that placed a call, or the one that answered an incoming
        one, tells the others. This device may never have known the call
        happened -- an outgoing call from the phone -- or may hold it as a
        missed call it heard ring. Either way the record is written under the
        call's own id, so ChatHistory.add_message merges it onto whatever is
        already there rather than adding a second row.
        """
        # Self only. A record filed by anyone else would be a stranger
        # writing into this user's call history, which is not a thing the
        # protocol allows: the type is account-to-own-account.
        if sender_uri is not None:
            sender = str(sender_uri).split(':', 1)[-1].split(';', 1)[0]
            if sender != str(account.id):
                BlinkLogger().log_warning('[cdr] ignoring a call record for %s sent by %s'
                                          % (account.id, sender))
                return

        record = call_record(content, metadata)
        if record is None or not record.get('sessionId'):
            BlinkLogger().log_debug('[cdr] ignoring an unreadable call record for %s'
                                    % account.id)
            return

        # Our own message, forked back to us. Harmless -- merging a record
        # onto itself changes nothing -- but there is no reason to write.
        origin = str((record.get('local') or {}).get('deviceId') or '')
        if origin and origin == str(this_device_id() or ''):
            return

        # It reached us from another device, so it saw a leg of the call this
        # one did not. `source` says how far to trust it against what is
        # already stored; see merge_call_records.
        record = dict(record, source='device')

        direction = str(record.get('direction') or 'incoming')
        remote_uri = canonical_pstn_uri(record.get('remoteParty') or '', account)
        local_uri = str(account.id)
        if not remote_uri:
            return

        summary = call_summary(record, this_device_id()) or 'Call'
        media_type = dominant_media((record.get('local') or {}).get('streams')
                                    or record.get('media'))
        timestamp = record.get('startTime') or str(ISOTimestamp.now())

        self._syncLog(account)('[cdr] %s %s call %s from another device of %s'
                               % (direction, record.get('outcome'),
                                  record['sessionId'], account.id))

        ChatHistory().add_message(
            record['sessionId'], media_type, local_uri, remote_uri, direction,
            remote_uri if direction == 'incoming' else local_uri,
            local_uri if direction == 'incoming' else remote_uri,
            timestamp, summary, CALL_CONTENT_TYPE, "0", MSG_STATE_DELIVERED,
            call_id=record['sessionId'], metadata=json.dumps(record))

        self.drawCallRecord(account, remote_uri, record)

    @objc.python_method
    @run_in_gui_thread
    def drawCallRecord(self, account, remote_uri, record):
        """Draw a call into its conversation, if that conversation is open.

        Called by the device that observed the call and by the sync that
        receives another device's report of one. The row is already written
        either way; this is only the view catching up, so a call finishing
        while its transcript is in front of the user appears there instead
        of waiting for the window to be closed and opened again.

        On the GUI thread: the callers are the SIP notification thread and
        the session controller's own, and the conversations it looks
        through are AppKit views the main thread owns.
        """
        try:
            viewer = self._viewerForContact(account, remote_uri)
        except Exception as e:
            BlinkLogger().log_debug('[cdr] cannot find the conversation for %s: %s'
                                    % (remote_uri, e))
            return
        if viewer is not None:
            viewer.noteCallRecord(record)

    @objc.python_method
    @run_in_gui_thread
    def refreshCallRecord(self, account, remote_uri, record):
        """Update a call bubble already on screen; never draw a new one.

        For corrections to an old call -- a SIP trace link the server
        history adds to a row written long ago. drawCallRecord would append
        such a call to the end of an open transcript when it is not there.
        """
        msgid = str((record or {}).get('sessionId') or '')
        if not msgid:
            return
        try:
            viewer = self._viewerForContact(account, remote_uri)
        except Exception as e:
            BlinkLogger().log_debug('[cdr] cannot find the conversation for %s: %s'
                                    % (remote_uri, e))
            return
        chat = getattr(viewer, 'chatViewController', None) if viewer is not None else None
        if chat is not None and chat.hasRenderedMessage(msgid):
            chat.updateCallMessage(msgid, record)

    # ===== application/sylk-data-export ======================================
    #
    # A Sylk Mobile device of this account started its data export and told
    # its siblings where to find it. We take the history it offers, add-only,
    # through the Data import panel. Spec: sylk-mobile docs/export/Readme.md.

    _dataImport = None

    @objc.python_method
    def handleDataExportAnnouncement(self, account, content, sender_uri=None):
        if DataImport is None or account is None or account is BonjourAccount():
            return
        if sender_uri is not None:
            sender = str(sender_uri).split(':', 1)[-1].split(';', 1)[0]
            if sender != str(account.id):
                BlinkLogger().log_warning('[import] Ignoring a data export announcement for %s sent by %s'
                                          % (account.id, sender))
                return
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'replace')
        content = content or ''
        if '-----BEGIN PGP MESSAGE-----' in content:
            content = self._decrypt_pgp_for_account(str(account.id), content)
            if content is None:
                BlinkLogger().log_info('[import] Cannot decrypt the data export announcement for %s'
                                       % account.id)
                return
            if isinstance(content, bytes):
                content = content.decode('utf-8', 'replace')
        announcement = DataImport.parse_announcement(content)
        if announcement is None:
            BlinkLogger().log_info('[import] Unreadable data export announcement for %s' % account.id)
            return
        if DataExport is not None and announcement['key'] in DataExport.ACTIVE_TOKENS:
            return      # our own export, relayed back to us
        if not DataImport.is_fresh(announcement['timestamp']):
            BlinkLogger().log_info('[import] Ignoring a stale data export announcement from %s'
                                   % announcement['server'])
            return
        BlinkLogger().log_info('[import] %s is exporting its data at %s (%s)'
                               % (account.id, announcement['server'],
                                  'encrypted' if announcement['enc'] else 'not encrypted'))
        self._openDataImport(account, announcement)

    @objc.python_method
    @run_in_green_thread
    def sendDataExportAnnouncement(self, account, payload):
        """Tell the other devices of the account that this one is exporting (Export to device): the
        payload PGP-encrypted to the account's own public key, as application/sylk-data-export to the
        account itself. Not kept in the journal: a replay would be stale by the time anyone read it."""
        key_file = '%s/%s.pubkey' % (self.keys_path, account.id)
        try:
            public_key, _ = pgpy.PGPKey.from_file(key_file)
            content = str(public_key.encrypt(pgpy.PGPMessage.new(payload)))
        except Exception as e:
            BlinkLogger().log_error('[export] Cannot encrypt the export announcement to %s: %s' % (key_file, e))
            return
        BlinkLogger().log_info('[export] Announcing the export to the other devices of %s' % account.id)
        try:
            self.sendMessage(account, content, DATA_EXPORT_CONTENT_TYPE,
                             extra_headers=[Header(AddressbookNotify.SKIP_JOURNAL_HEADER, 'yes')])
        except Exception as e:
            BlinkLogger().log_error('[export] Cannot send the export announcement for %s: %s' % (account.id, e))

    @objc.python_method
    @run_in_gui_thread
    def _openDataImport(self, account, announcement):
        if DataImportController is None:
            BlinkLogger().log_info('[import] This build has no Data import')
            return
        # the Data manager hosts the session in its Import section and comes forward on it
        from DataManagerWindow import DataManagerController
        controller = DataManagerController.sharedController().openImport(account, announcement, self)
        if controller is not None:
            self._dataImport = controller

    @objc.python_method
    def dataImportClosed(self, controller):
        if self._dataImport is controller:
            self._dataImport = None

    @objc.python_method
    @run_in_thread('sms_sync')
    def applyImportedEntries(self, account, entries, finished=None):
        """Write rows imported from another device, as a journal page is.

        On the sms_sync thread, so an import never interleaves with a sync,
        and in bulk, so a thousand rows are one preview refresh and not a
        thousand. Each entry is (msg, direction, status, encryption,
        cpim_from, cpim_to), msg shaped like a journal entry.
        """
        contacts = set()
        self._journalBulkBegin()
        try:
            for msg, direction, status, encryption, cpim_from, cpim_to in entries:
                try:
                    self._persist_journal_message(account, msg, direction, status, encryption,
                                                  cpim_from=cpim_from, cpim_to=cpim_to, unread=False)
                    if msg.get('contact'):
                        contacts.add(msg['contact'])
                except Exception as e:
                    BlinkLogger().log_error('[import] Cannot store message %s: %s'
                                            % (msg.get('message_id'), e))
        finally:
            self._journalBulkEnd()
        try:
            self._finishJournalApply(account, contacts, {})
        except Exception as e:
            BlinkLogger().log_error('[import] Cannot refresh after the import: %s' % e)
        if finished is not None:
            finished()

    @objc.python_method
    def handleAddressbookNotify(self, account, content, sender_uri=None):
        """A tick from one of our own devices: arm a jittered refetch."""
        # Self only. Nobody else gets to make us re-read our addressbook: the
        # type is defined as account-to-own-account, and honouring it from a
        # stranger would hand any sender a way to keep this client fetching.
        if sender_uri is not None:
            sender = str(sender_uri).split(':', 1)[-1].split(';', 1)[0]
            if sender != str(account.id):
                BlinkLogger().log_warning('[ab] [notify] Ignoring an addressbook tick for %s sent by %s'
                                          % (account.id, sender))
                return
        tick = AddressbookNotify.parse_tick(content)
        if tick is None:
            return
        if tick['origin'] and tick['origin'] == str(SIPSimpleSettings().instance_id):
            return          # our own message, forked back to us
        # Freshness is judged HERE, on arrival, and never again when the jitter
        # expires: a 30s delay on a 110s-old tick must not discard a fetch that
        # is still wanted.
        if not AddressbookNotify.is_fresh(tick['timestamp']):
            BlinkLogger().log_debug('[ab] [notify] Ignoring a stale addressbook tick for %s' % account.id)
            return
        state = self._abNotifyState(account)
        if tick['truncated'] or tick['contact_ids'] is None:
            state['full'] = True
        state['contacts'].update(tick['contact_ids'] or ())
        state['groups'].update(tick['group_ids'] or ())
        delay = state['scheduler'].schedule()
        if delay is None:
            BlinkLogger().log_debug('[ab] [notify] Addressbook tick merged into the fetch already coming for %s'
                                    % account.id)
            return
        BlinkLogger().log_info('[ab] [notify] The addressbook of %s changed on another device; fetching in %ds'
                               % (account.id, round(delay)))
        state['fetch_armed'] = True
        call_later(delay, self._abFireNotifyFetch, account)

    @objc.python_method
    def _abFireNotifyFetch(self, account):
        state = self._abNotifyState(account)
        state['fetch_armed'] = False
        manager = getattr(account, 'xcap_manager', None)
        if manager is None:
            return
        fetch, retry_in, backed_off = state['scheduler'].fire(self._abManagerSettled(manager))
        if not fetch:
            if backed_off:
                BlinkLogger().log_warning('[ab] [notify] Too many addressbook fetches for %s -- backing off'
                                          % account.id)
            if retry_in is not None:
                state['fetch_armed'] = True
                call_later(retry_in, self._abFireNotifyFetch, account)
            return
        if state['full']:
            BlinkLogger().log_info('[ab] [notify] Fetching the addressbook of %s (the sender could not say what changed)'
                                   % account.id)
        else:
            BlinkLogger().log_info('[ab] [notify] Fetching the addressbook of %s (%d contact(s), %d group(s) changed)'
                                   % (account.id, len(state['contacts']), len(state['groups'])))
        # The ids scope the log, never the fetch: XCAP has no way to ask for
        # part of a document, so this is always the whole resource-lists. Only
        # that document -- pres-rules and dialog-rules are out of scope and are
        # never pulled by a tick.
        state['contacts'].clear()
        state['groups'].clear()
        state['full'] = False
        state['awaiting_reload'] = True
        self._abSendFetchCommand(manager)
        # Say so if the fetch brings nothing back. Checked late because a real
        # change reaches insync BEFORE _load_data runs (see _CH_update), so an
        # immediate test would call every successful fetch a failure.
        call_later(20.0, self._abReportFetchOutcome, account)

    @objc.python_method
    @run_in_twisted_thread
    def _abSendFetchCommand(self, manager):
        # UNCONDITIONAL. Document.fetch() always sends If-None-Match with the
        # cached etag, and a 304 takes _CH_fetch's early return: straight back
        # to insync, no _load_data, no XCAPManagerDidReloadData -- the change is
        # silently dropped. That is the right behaviour for the periodic poll it
        # was written for, and the wrong one here: a tick is another device
        # asserting that the document HAS changed, which is better information
        # than an etag the server may not have bumped for the write. Observed on
        # 2026-09-08: a display name edited on the phone, the tick delivered and
        # acted on, and the GET answered 304 twenty seconds later.
        #
        # Dropping the etag is safe at exactly this point and no other: we only
        # get here settled (insync, empty journal), so no update() is waiting to
        # PUT with If-Match, and _CH_fetch stores the fresh etag before the
        # normalize pass can write anything.
        try:
            document = manager.resource_lists
            if document.etag is not None:
                BlinkLogger().log_debug('[ab] [notify] Asking for the addressbook without the cached etag %s: '
                                        'another device says it changed' % document.etag)
                document.etag = None
        except (AttributeError, ReferenceError):
            pass
        # The command channel is a green queue read by the manager's own
        # greenlet; sipsimple schedules onto it from the twisted thread and so
        # do we.
        try:
            manager.command_channel.send(Command('fetch', documents=set(AddressbookNotify.FETCH_DOCUMENTS)))
        except Exception as e:
            BlinkLogger().log_error('[ab] [notify] Could not ask for an addressbook fetch: %s' % e)

    @objc.python_method
    def _abReportFetchOutcome(self, account):
        """Did the fetch we asked for actually deliver a new addressbook?

        It has to be asked, because a failed fetch is not retried by anything
        below us. _CH_fetch does have a 60-second retry, but it hangs off an
        XCAPError propagating out of _fetch_documents, and _fetch_one_document
        deliberately swallows that (a network blip mid-fetch is ordinary and
        the periodic poll would come round again). For a fetch WE asked for
        there is no poll coming round: the tick was the only prompt, it has
        been consumed, and a document that failed to parse -- seen for real on
        2026-09-08, transient corruption that was gone minutes later -- would
        otherwise freeze this account's addressbook until something unrelated
        happened to trigger another fetch.

        So: one retry, then say so. Once, not a loop -- if the second attempt
        also brings nothing back the problem is not going to be solved by
        asking a third time, and the fetch scheduler's own floor and fuse still
        apply to both.
        """
        state = self._abNotifyState(account)
        if not state['awaiting_reload']:
            state['retried'] = False
            return
        manager = getattr(account, 'xcap_manager', None)
        if manager is not None and not state['retried']:
            state['retried'] = True
            BlinkLogger().log_info('[ab] [notify] The addressbook of %s did not arrive -- asking once more'
                                   % account.id)
            self._abSendFetchCommand(manager)
            call_later(20.0, self._abReportFetchOutcome, account)
            return
        state['awaiting_reload'] = False
        state['retried'] = False
        BlinkLogger().log_warning('[ab] [notify] The addressbook of %s was fetched twice because another device '
                                  'said it changed, and neither attempt returned a document this '
                                  'client could use -- check the XCAP trace for a parse error or a '
                                  'failed GET' % account.id)

    @objc.python_method
    def _NH_XCAPManagerDidAddContact(self, sender, data):
        self._abNoteXCAPChange(sender, 'contact', getattr(data.contact, 'id', None), op='add', data=data)

    @objc.python_method
    def _NH_XCAPManagerDidUpdateContact(self, sender, data):
        self._abNoteXCAPChange(sender, 'contact', getattr(data.contact, 'id', None), op='update', data=data)

    @objc.python_method
    def _NH_XCAPManagerDidRemoveContact(self, sender, data):
        self._abNoteXCAPChange(sender, 'contact', getattr(data.contact, 'id', None), op='remove', data=data)

    @objc.python_method
    def _NH_XCAPManagerDidAddGroup(self, sender, data):
        self._abNoteXCAPChange(sender, 'group', getattr(data.group, 'id', None), op='add', data=data)

    @objc.python_method
    def _NH_XCAPManagerDidUpdateGroup(self, sender, data):
        self._abNoteXCAPChange(sender, 'group', getattr(data.group, 'id', None), op='update', data=data)

    @objc.python_method
    def _NH_XCAPManagerDidRemoveGroup(self, sender, data):
        self._abNoteXCAPChange(sender, 'group', getattr(data.group, 'id', None), op='remove', data=data)

    @objc.python_method
    def _NH_XCAPManageDidAddGroupMember(self, sender, data):
        self._abNoteXCAPChange(sender, 'group', getattr(data.group, 'id', None), op='add-member', data=data)

    @objc.python_method
    def _NH_XCAPManageDidRemoveGroupMember(self, sender, data):
        self._abNoteXCAPChange(sender, 'group', getattr(data.group, 'id', None), op='remove-member', data=data)

    @objc.python_method
    def _abLifecycleElapsed(self, account):
        started = self._ab_lifecycle_started.get(str(account.id))
        return '' if started is None else ' (%.1fs since the manager started)' % (time.time() - started)

    @objc.python_method
    def _NH_XCAPManagerDidChangeState(self, sender, data):
        """insync is the moment our journal reached the server.

        Announcing before that would send the other devices to fetch a document
        we have not finished writing -- and the manager passes through insync
        between the batches of a long edit, which is why the debounce sits on
        top of this rather than instead of it.
        """
        account = self._abAccountForManager(sender)
        if account is None:
            return
        key = str(account.id)
        if key not in self._ab_lifecycle_started:
            self._ab_lifecycle_started[key] = time.time()
        # SIPManager already logs every state transition; what is missing is the
        # FIRST insync -- until then no write of ours has reached the server and
        # the document we hold is whatever the cache had.
        if data.state != 'insync':
            return
        if not self._ab_notify.get(key, {}).get('announced_ready'):
            self._abNotifyState(account)['announced_ready'] = True
            manager = getattr(account, 'xcap_manager', None)
            BlinkLogger().log_info('[ab] [lifecycle] Addressbook of %s is in sync and open for writes%s'
                                   % (account.id, self._abLifecycleElapsed(account)))
            if manager is not None and manager.journal:
                BlinkLogger().log_info('[ab] [lifecycle] Addressbook of %s still has %d queued operation(s)'
                                       % (account.id, len(manager.journal)))
        state = self._abNotifyState(account)
        following = state['scheduler'].done()
        if following is not None and not state['fetch_armed']:
            state['fetch_armed'] = True
            call_later(following, self._abFireNotifyFetch, account)
        self._abArmNotify(sender)

    @objc.python_method
    def _NH_XCAPManagerDidReloadData(self, sender, data):
        try:
            account = sender.account
        except (AttributeError, ReferenceError):
            return
        self.key_escrow_checked.add(account.id)

        _notify_state = self._abNotifyState(account)
        BlinkLogger().log_info('[ab] [lifecycle] Addressbook of %s: a new document arrived, applying it%s'
                               % (account.id, self._abLifecycleElapsed(account)))
        self._abLogOrigins(account, data)
        if _notify_state['awaiting_reload']:
            _notify_state['awaiting_reload'] = False
            _notify_state['retried'] = False
            BlinkLogger().log_info('[ab] [notify] The addressbook of %s reloaded after another device changed it'
                                   % account.id)

        # Nothing this handler writes announces itself: it is this device
        # catching up with the document it has just been handed, and every
        # other device reaches the same place from the same document on its
        # own load. Announcing it would mean device A's write wakes device B,
        # whose repair writes back, which wakes A.
        self.suppressAddressbookNotifications()
        try:
            self.stripContactEscrow(account)
            self.unsubscribeDeletedContacts()
        finally:
            self.resumeAddressbookNotifications()

        # the checks of the address book that ask the user (contacts in Deleted
        # and in other groups, presence shared but not subscribed to)
        from AddressbookChecks import AddressbookChecks
        AddressbookChecks().schedule()

    AB_ORIGIN_CAP = 50

    @objc.python_method
    def _abLogOrigins(self, account, data):
        """Say which device changed what, for every document that arrives.

        Compared against the last document seen for this account, kept on
        disk so that a change made while Blink was not running -- the case
        that matters most -- is still attributed on the next launch. Read-only
        with respect to the addressbook.
        """
        try:
            addressbook = getattr(data, 'addressbook', None)
            if addressbook is None:
                return
            path = ApplicationData.get('addressbook_origins/%s.json' % account.id)
            previous = AddressbookOrigin.load_snapshot(path)
            changes, snapshot = AddressbookOrigin.diff_document(addressbook, previous, this_device_id())
            AddressbookOrigin.save_snapshot(path, snapshot)
            if changes is None:
                BlinkLogger().log_info('[ab] [origin] Addressbook of %s: baseline of %d contact(s), %d group(s) '
                                       '-- changes are attributed from the next document on'
                                       % (account.id, len(snapshot['contacts']), len(snapshot['groups'])))
                return
            if not changes:
                return
            BlinkLogger().log_info('[ab] [origin] Addressbook of %s: %d change(s) since the last document'
                                   % (account.id, len(changes)))
            for line in AddressbookOrigin.format_changes(changes, cap=self.AB_ORIGIN_CAP):
                BlinkLogger().log_info('[ab] [origin]   %s' % line)
        except Exception as e:
            BlinkLogger().log_info('[ab] [origin] cannot attribute the changes in the addressbook of %s: %s'
                                   % (getattr(account, 'id', '?'), e))

    # PGP key status: whether the account can use PGP, and the key on this
    # device, in the account storage escrow and on the server

    @objc.python_method
    @run_in_gui_thread
    def checkKeyStatus(self, account, why):
        if account is None or not account.enabled:
            return
        if account is BonjourAccount():
            support = 'PGP supported (Bonjour, no server)'
        elif pgp_messaging_possible(account):
            support = 'PGP supported (%s runs SylkServer)' % account.id.domain
        else:
            support = 'PGP not supported: %s does not run SylkServer' % account.id.domain
        if self.pgp_support_logged.get(account.id) != support:
            self.pgp_support_logged[account.id] = support
            BlinkLogger().log_info('[pgp] %s: %s' % (account.id, support))
        if account is BonjourAccount() or not pgp_messaging_possible(account):
            return
        if self.server_key_state.get(account.id, 'unknown') in ('unknown', 'failed'):
            self.lookupOwnServerKey(account)
        self.logKeyStatus(account, why)
        if account.sms.enable_pgp and not self._hasPrivateKey(account):
            # no key here: decided at start, not when the first conversation opens, as Blink Qt does.
            # Generated silently when nobody has one; otherwise the user is asked (the panel says
            # when another device has it). offerKeyGeneration waits for the addressbook and the
            # server, and asks once per run
            self.offerKeyGeneration(account)

    @objc.python_method
    @run_in_gui_thread
    def logKeyStatus(self, account, why, force=False):
        if account is BonjourAccount() or not pgp_messaging_possible(account):
            return
        lines = key_status_lines(account, self.server_key_state.get(account.id, 'unknown'),
                                 self.server_public_key.get(account.id),
                                 self.server_key_reason.get(account.id))
        if not force and self.key_status_logged.get(account.id) == lines:
            return
        self.key_status_logged[account.id] = lines
        for line in lines:
            BlinkLogger().log_info('[pgp] %s: %s (%s)' % (account.id, line, why))

    @objc.python_method
    def lookupOwnServerKey(self, account):
        """Ask the server whether it holds a public key for our own account:
        a sylk-api-pgp-key-lookup to our own address. 200 means it has one
        (the key itself comes back as a text/pgp-public-key message from our
        own address), 404 that it has none, anything else that we do not know."""
        self.server_key_state[account.id] = 'asked'
        self.server_key_reason.pop(account.id, None)
        BlinkLogger().log_info('[pgp] %s: asking the server whether it holds our public key' % account.id)
        self._sendOwnKeyLookup(account)
        call_later(self.OWN_KEY_LOOKUP_TIMEOUT, self._ownKeyLookupTimedOut, account)

    @objc.python_method
    @run_in_thread('pgp-key-lookup')
    def _sendOwnKeyLookup(self, account):
        observer = _MessageResult(lambda code, reason: self._ownKeyLookupAnswered(account, code, reason))
        try:
            sent = self.sendMessage(account, 'Public key lookup', 'application/sylk-api-pgp-key-lookup', observer=observer)
        except Exception as e:
            sent, observer.reason = False, str(e)
        if not sent:
            self._ownKeyLookupAnswered(account, None, getattr(observer, 'reason', None) or 'not sent')

    @objc.python_method
    @run_in_gui_thread
    def _ownKeyLookupAnswered(self, account, code, reason):
        if self.server_key_state.get(account.id) != 'asked':
            return
        if code in (200, 202):
            self.server_key_state[account.id] = 'present'
        elif code == 404:
            self.server_key_state[account.id] = 'absent'
        else:
            self.server_key_state[account.id] = 'failed'
        self.server_key_reason[account.id] = '%s %s' % (code, reason) if code else reason
        BlinkLogger().log_info('[pgp] %s: key lookup answered %s %s -> %s'
                               % (account.id, code or '-', reason or '', self.server_key_state[account.id]))
        self.logKeyStatus(account, 'server answered')
        self.releaseKeyQuestion(account)

    @objc.python_method
    def _ownKeyLookupTimedOut(self, account):
        if self.server_key_state.get(account.id) == 'asked':
            self._ownKeyLookupAnswered(account, None, 'no answer in %d seconds' % self.OWN_KEY_LOOKUP_TIMEOUT)

    # Key generation

    @objc.python_method
    def keyQuestionAnswered(self, account):
        """All known: the escrow the account storage keeps (answered, failed, or waited for
        long enough) and the server's answer about our public key (present, absent or failed)."""
        storage = self._keyStorageAnswered(account) or account.id in self.key_storage_wait_over
        server = self.server_key_state.get(account.id) in ('present', 'absent', 'failed')
        return storage and server

    @objc.python_method
    @run_in_gui_thread
    def whenKeyQuestionAnswered(self, account, callback):
        if self.keyQuestionAnswered(account):
            callback(account)
            return
        waiters = self.key_question_waiters.setdefault(account.id, [])
        first = not waiters
        waiters.append(callback)
        if not first:
            return
        BlinkLogger().log_info('[pgp] %s: key generation waits for the account storage and the server key lookup' % account.id)
        if self.server_key_state.get(account.id, 'unknown') in ('unknown', 'failed'):
            self.lookupOwnServerKey(account)
        if not self._keyStorageAnswered(account):
            from KeyStorage import KeyStorage
            KeyStorage().fetch(account, 'key generation')
            call_later(self.KEY_STORAGE_WAIT, self._keyStorageWaitOver, account)

    @objc.python_method
    def _keyStorageWaitOver(self, account):
        if self._keyStorageAnswered(account):
            return
        from KeyStorage import KeyStorage
        if KeyStorage().awaiting_token(account):
            # a fresh profile: the storage URL is not known until the API token
            # arrives, which can take longer than KEY_STORAGE_WAIT after the first
            # escrow pass -- keep waiting, up to KEY_STORAGE_TOKEN_WAIT in all,
            # counted from the first registration: offline (not registered yet)
            # the token cannot even be asked for, so the wait does not run out
            if account.id not in self.registered_accounts:
                call_later(self.KEY_STORAGE_WAIT, self._keyStorageWaitOver, account)
                return
            waited = self.key_storage_token_waits.get(account.id, 0) + self.KEY_STORAGE_WAIT
            self.key_storage_token_waits[account.id] = waited
            if waited < self.KEY_STORAGE_TOKEN_WAIT:
                BlinkLogger().log_info('[pgp] %s: the account storage waits for the API token, the key question keeps waiting'
                                       % account.id)
                call_later(self.KEY_STORAGE_WAIT, self._keyStorageWaitOver, account)
                return
        BlinkLogger().log_info('[pgp] %s: the account storage did not answer in %ds, the key question goes on without it'
                               % (account.id, self.KEY_STORAGE_WAIT))
        self.key_storage_wait_over.add(account.id)
        self.releaseKeyQuestion(account)

    @objc.python_method
    @run_in_gui_thread
    def releaseKeyQuestion(self, account):
        if not self.keyQuestionAnswered(account):
            return
        for callback in self.key_question_waiters.pop(account.id, []):
            try:
                callback(account)
            except Exception as e:
                BlinkLogger().log_error('[pgp] %s: %s' % (account.id, e))

    @objc.python_method
    def _hasPrivateKey(self, account):
        keys_path = ApplicationData.get('keys')
        default_path = "%s/%s.privkey" % (keys_path, account.id)
        return (bool(account.sms.private_key) and os.path.exists(account.sms.private_key)) or os.path.exists(default_path)

    @objc.python_method
    def maySilentlyGenerateKey(self, account):
        """Only when nothing can carry a key we would orphan: the account storage
        answered that it keeps no escrow, and the server answered that it holds
        no public key for the account."""
        if account is BonjourAccount():
            return False
        try:
            from KeyStorage import KeyStorage
            if KeyStorage().state(account) != 'absent':
                return False
        except Exception:
            return False
        return self.server_key_state.get(account.id) == 'absent'

    @objc.python_method
    @run_in_gui_thread
    def offerKeyGeneration(self, account):
        """A conversation needs our private key and there is none: generate one
        silently when that is safe, otherwise ask -- but only once the addressbook
        and the server have said what they know."""
        if account is None or account is BonjourAccount() or not account.enabled:
            return
        if not pgp_messaging_possible(account) or self._hasPrivateKey(account):
            return
        if account.id in self.key_generation_declined or account.id in self.key_generation_running:
            return
        if any(getattr(callback, '__name__', '') == '_keyGenerationDecided' for callback in self.key_question_waiters.get(account.id, ())):
            return
        self.whenKeyQuestionAnswered(account, self._keyGenerationDecided)

    @objc.python_method
    def _keyGenerationDecided(self, account):
        if self._hasPrivateKey(account) or account.id in self.key_generation_running:
            return      # restored from the escrow meanwhile, or being made
        if self.maySilentlyGenerateKey(account):
            BlinkLogger().log_info('[pgp] %s: no key on this device, in the account storage or on the server: '
                                   'generating one' % account.id)
            self.generateKeyInBackground(account, silent=True)
        else:
            self.showGeneratePrivateKeyPanel(account)

    @objc.python_method
    def generateKeyInBackground(self, account, silent=False):
        if account.id in self.key_generation_running:
            return
        self.key_generation_running.add(account.id)
        self._makeKey(account, silent)

    @objc.python_method
    @run_in_thread('pgp-keygen')
    def _makeKey(self, account, silent):
        started = time.time()
        try:
            key = new_pgp_keypair(account)
        except Exception as e:
            self._keyMade(account, None, str(e), silent, 0)
        else:
            self._keyMade(account, key, None, silent, time.time() - started)

    @objc.python_method
    @run_in_gui_thread
    def _keyMade(self, account, key, error, silent, seconds):
        self.key_generation_running.discard(account.id)
        if key is not None:
            try:
                install_pgp_keypair(account, key)
            except Exception as e:
                key, error = None, str(e)
        if key is None:
            BlinkLogger().log_error('PGP key generation failed for %s: %s' % (account.id, error))
            if not silent:
                alert = NSAlert.alloc().init()
                alert.setMessageText_(NSLocalizedString("Key Generation Failed", "Window title"))
                alert.setInformativeText_(error or '')
                alert.addButtonWithTitle_(NSLocalizedString("OK", "button"))
                alert.runModal()
            return
        BlinkLogger().log_info('PGP key generated for %s in %.1fs%s' % (account.id, seconds, ' (silently)' if silent else ''))
        try:
            record_key_provenance(account, 'generated')
        except Exception as e:
            BlinkLogger().log_error('[pgp] Cannot record where the key of %s came from: %s' % (account.id, e))
        self.private_keys.pop(account.id, None)     # drop the cached miss
        self.resetDecryption(account)               # same path, no settings change: said here
        # the new key goes into the escrow in the account storage, so another device adopts it
        try:
            self.escrow_repaired.discard(account.id)
            self.repairMissingEscrow(account)
        except Exception as e:
            BlinkLogger().log_error('Key escrow after generating a key for %s failed: %s' % (account.id, e))
        for viewer in list(self.allViewers()):
            if getattr(viewer, 'account', None) is account:
                try:
                    viewer.load_private_key()
                except Exception:
                    pass
        self.logKeyStatus(account, 'key generated')

    @objc.python_method
    @run_in_gui_thread
    def serverPublicKeyReceived(self, account, public_key):
        self.server_public_key[account.id] = public_key
        if self.server_key_state.get(account.id) in ('asked', 'unknown', 'failed'):
            self.server_key_state[account.id] = 'present'
        self.logKeyStatus(account, 'server sent our public key')

    @objc.python_method
    def _NH_SylkServerConfigurationDidChange(self, sender, data):
        # On a first run the domain may not be known to run SylkServer yet, and
        # the key work below was skipped for it: do it now for that domain.
        for account in AccountManager().get_accounts():
            if account is BonjourAccount() or account.id.domain != data.domain:
                continue
            self.checkKeyStatus(account, 'SylkServer configuration')
            if not pgp_messaging_possible(account):
                continue
            self.runEscrowPass(account)

    @objc.python_method
    def runEscrowPass(self, account):
        """Restore, repair and re-encrypt the escrow in the account storage
        (SylkServer docs/PRIVATE-KEY-STORAGE.md). Waits for the storage to answer
        (or fail), and runs again whenever what it keeps changes."""
        if not pgp_messaging_possible(account):
            # no PGP for an account whose domain does not run SylkServer:
            # nothing to restore, report or escrow, and nothing logged
            return

        if not self._keyStorageAnswered(account):
            from KeyStorage import KeyStorage
            if account.id not in self.key_storage_waiting:
                self.key_storage_waiting.add(account.id)
                BlinkLogger().log_info('[pgp] Key escrow: waiting for the account storage of %s before the escrow pass' % account.id)
            KeyStorage().fetch(account, 'escrow pass')
            return

        # Restore BEFORE reporting: a restore in the same pass changes what
        # the report says, so one pass tells one story.
        try:
            self.restorePrivateKeyFromStorage(account)
        except Exception as e:
            BlinkLogger().log_error('Key escrow restore failed for %s: %s'
                                    % (getattr(account, 'id', '?'), e))

        try:
            self.repairMissingEscrow(account)
        except Exception as e:
            BlinkLogger().log_error('Key escrow repair failed for %s: %s'
                                    % (getattr(account, 'id', '?'), e))

        try:
            self.reencryptEscrowIfNeeded(account)
        except Exception as e:
            BlinkLogger().log_error('Key escrow password check failed for %s: %s'
                                    % (getattr(account, 'id', '?'), e))

        try:
            self.stripContactEscrow(account)
        except Exception as e:
            BlinkLogger().log_error('Key escrow: clearing the old escrow on the own contact of %s failed: %s'
                                    % (getattr(account, 'id', '?'), e))

        self.logKeyStatus(account, 'escrow pass')
        self.releaseKeyQuestion(account)

        # may ask the user
        try:
            self.escrowImportedKey(account)
        except Exception as e:
            BlinkLogger().log_error('Key escrow of the imported key of %s failed: %s' % (account.id, e))

        # may ask the user
        try:
            self.reconcileWithEscrow(account)
        except Exception as e:
            BlinkLogger().log_error('[pgp] Reconciling the key of %s with the escrow failed: %s' % (account.id, e))

    @objc.python_method
    def stripContactEscrow(self, account):
        """Clear the escrow formerly kept on our own XCAP contact, once the
        account storage keeps one. Once per run and account: an older client may
        put it back, and the two must not bounce the contact between them."""
        if account.id in self.escrow_stripped or not getattr(account, 'xcap', None) or not account.xcap.enabled:
            return
        if strip_contact_escrow(account):
            self.escrow_stripped.add(account.id)

    @objc.python_method
    def _keyStorageAnswered(self, account):
        """Whether the account storage has said what escrow it keeps: answered, failed, or not
        asked (no storage for the account, PGP off)."""
        from KeyStorage import KeyStorage
        storage = KeyStorage()
        return not storage._wanted(account) or storage.state(account) in ('present', 'absent', 'invalid', 'unsupported', 'failed')

    @objc.python_method
    def _NH_BlinkKeyStorageDidChange(self, sender, data):
        # What the account storage keeps of the escrow changed (or it answered
        # for the first time): the escrow pass runs again, so a key escrowed by
        # another device is restored here at once.
        account = data.account
        waited = account.id in self.key_storage_waiting
        self.key_storage_waiting.discard(account.id)
        if waited or data.state in ('present', 'absent'):
            self.suppressAddressbookNotifications()
            try:
                self.runEscrowPass(account)
            finally:
                self.resumeAddressbookNotifications()
        else:
            self.releaseKeyQuestion(account)

    @objc.python_method
    def repairMissingEscrow(self, account):
        """Put the escrow back when the account storage keeps none.

        An account holding a key with nothing escrowed repairs itself. This is
        deliberately the ONLY automatic write: no escrow means writing one
        cannot displace anyone's key, while every other mismatch between a
        local key and an escrow is a decision for the user.
        """
        if not escrow_is_missing(account):
            self.escrow_repaired.discard(account.id)
            return
        if account.id in self.escrow_repaired:
            return

        self.escrow_repaired.add(account.id)
        BlinkLogger().log_info('Key escrow: %s holds a key but the account storage keeps no escrow for it '
                               '-- restoring the backup' % account.id)
        written, reason = write_escrow(account)
        if not written:
            BlinkLogger().log_info('Key escrow: could not restore the backup for %s -- %s'
                                   % (account.id, reason))

    @objc.python_method
    def keyImported(self, account):
        """A key was imported from another device: escrow it in the account
        storage now rather than on some later pass."""
        if account is None or account is BonjourAccount() or not pgp_messaging_possible(account):
            return
        self.key_imported_pending.add(account.id)
        self.escrow_repaired.discard(account.id)
        self.password_checked.pop(account.id, None)
        self.escrowImportedKey(account)

    @objc.python_method
    def escrowImportedKey(self, account):
        """No escrow, or one of the same key: repair and re-encrypt as needed.
        An escrow of ANOTHER key is that key's only server copy, so it is
        replaced only when the user says so."""
        if account.id not in self.key_imported_pending:
            return
        from KeyStorage import KeyStorage
        if not KeyStorage().writable(account):
            BlinkLogger().log_info('Key escrow: the account storage of %s has not answered yet, '
                                   'the imported key is saved on the server once it has' % account.id)
            return
        self.key_imported_pending.discard(account.id)
        # the storage has answered: the imported key is now one installed knowing the
        # escrow, so whatever is decided below is not decided again by reconcileWithEscrow
        record_key_provenance(account, 'imported')

        record = foreign_escrow(account)
        if record is None:
            self.suppressAddressbookNotifications()
            try:
                self.repairMissingEscrow(account)
                self.reencryptEscrowIfNeeded(account)
            finally:
                self.resumeAddressbookNotifications()
            return

        old = key_fingerprint(record.get('public_key'))
        try:
            with open(account.sms.public_key, 'rb') as fd:
                new = key_fingerprint(fd.read())
        except (IOError, OSError, TypeError):
            new = None
        unknown = NSLocalizedString("unknown", "label")
        old_id = old[-16:].upper() if old else unknown
        new_id = new[-16:].upper() if new else unknown
        BlinkLogger().log_info('Key escrow: the account storage of %s keeps a backup of key %s, saved %s by "%s", '
                               'not of the imported key %s: asking'
                               % (account.id, old_id, record.get('timestamp', '?'), record.get('device', '?'), new_id))

        alert = NSAlert.alloc().init()
        alert.setMessageText_(NSLocalizedString("Replace PGP key backup", "Window title"))
        alert.setInformativeText_(NSLocalizedString("The server keeps a backup of another PGP key for %s.\n\nKey on the server: %s, saved %s by %s\nImported key: %s\n\nReplace the backup with the imported key? The key on the server can then no longer be restored on a new device, and messages encrypted to it cannot be read there.", "label")
                                  % (account.id, old_id, record.get('timestamp', '?'), record.get('device', '?'), new_id))
        alert.addButtonWithTitle_(NSLocalizedString("Keep", "button"))
        alert.addButtonWithTitle_(NSLocalizedString("Replace", "button"))
        if alert.runModal() == NSAlertFirstButtonReturn:
            BlinkLogger().log_info('Key escrow: the user kept the backup of key %s for %s' % (old_id, account.id))
            return
        BlinkLogger().log_info('Key escrow: the user chose to replace the backup of key %s for %s with the imported key %s'
                               % (old_id, account.id, new_id))
        # announced: the storage tells the other devices (application/sylk-storage-changed)
        written, reason = write_escrow(account, force=True)
        if not written:
            failed = NSAlert.alloc().init()
            failed.setMessageText_(NSLocalizedString("Replace PGP key backup", "Window title"))
            failed.setInformativeText_(NSLocalizedString("The backup of %s was not replaced: %s", "label") % (account.id, reason or ''))
            failed.addButtonWithTitle_(NSLocalizedString("OK", "button"))
            failed.runModal()

    @objc.python_method
    def reconcileWithEscrow(self, account):
        """This device holds a key and the account storage an escrow of another one:
        decide which is the account's key (KeyEscrow.reconcile_decision), adopting the
        escrowed one or asking. Once per pair of keys per run; an imported key waiting
        for its own question (escrowImportedKey) is left to it."""
        if account.id in self.key_imported_pending:
            return
        action, reason, details = reconcile_decision(account)
        if details is None:
            return
        pair = (account.id, details['local_fingerprint'], details['escrow_fingerprint'])
        if pair in self.key_reconciled:
            return
        self.key_reconciled.add(pair)
        local_id = details['local_fingerprint'][-16:]
        escrow_id = details['escrow_fingerprint'][-16:]
        if action is None:
            BlinkLogger().log_info('[pgp] %s: the escrow keeps key %s, this device uses key %s: %s, left as it is'
                                   % (account.id, escrow_id, local_id, reason))
            return
        BlinkLogger().log_info('[pgp] %s: the escrow keeps key %s, this device uses key %s: %s -> %s'
                               % (account.id, escrow_id, local_id, reason, action))
        if action == 'adopt':
            self._adoptEscrowedKey(account, local_id)
            return

        def created(when):
            return when.strftime('%Y-%m-%d %H:%M') if when else NSLocalizedString("unknown", "label")
        server_fp = key_fingerprint(self.server_public_key.get(account.id))
        server_fp = str(server_fp).replace(' ', '').upper() if server_fp else None
        if server_fp == details['escrow_fingerprint']:
            published = NSLocalizedString("The server publishes the key on the server to your contacts.", "label")
        elif server_fp == details['local_fingerprint']:
            published = NSLocalizedString("The server publishes the key of this device to your contacts.", "label")
        else:
            published = NSLocalizedString("It is not known which key the server publishes to your contacts.", "label")
        alert = NSAlert.alloc().init()
        alert.setMessageText_(NSLocalizedString("Two PGP keys", "Window title"))
        alert.setInformativeText_(NSLocalizedString("The server keeps a backup of another PGP key for %s than the one this device uses.\n\nKey on the server: %s, created %s, saved %s by %s\nKey of this device: %s, created %s\n\n%s\n\nMessages encrypted to the key that is not used cannot be read. The key not used is kept on this device, not deleted.", "label")
                                  % (account.id, escrow_id, created(details['escrow_created']),
                                     details.get('escrow_timestamp') or '?', details.get('escrow_device') or '?',
                                     local_id, created(details['local_created']), published))
        alert.addButtonWithTitle_(NSLocalizedString("Use the Key on the Server", "button"))
        alert.addButtonWithTitle_(NSLocalizedString("Keep This Device's Key", "button"))
        if alert.runModal() == NSAlertFirstButtonReturn:
            BlinkLogger().log_info('[pgp] %s: the user chose the key on the server (%s)' % (account.id, escrow_id))
            self._adoptEscrowedKey(account, local_id)
            return
        BlinkLogger().log_info('[pgp] %s: the user kept the key of this device (%s), replacing the backup of key %s'
                               % (account.id, local_id, escrow_id))
        record_key_provenance(account, 'kept')
        # announced: the storage tells the other devices (application/sylk-storage-changed)
        written, why = write_escrow(account, force=True)
        if not written:
            failed = NSAlert.alloc().init()
            failed.setMessageText_(NSLocalizedString("Replace PGP key backup", "Window title"))
            failed.setInformativeText_(NSLocalizedString("The backup of %s was not replaced: %s", "label") % (account.id, why or ''))
            failed.addButtonWithTitle_(NSLocalizedString("OK", "button"))
            failed.runModal()

    @objc.python_method
    def _adoptEscrowedKey(self, account, local_id):
        restored, why = restore_from_storage(account, replace=True)
        if not restored:
            BlinkLogger().log_error('[pgp] %s: the key on the server could not be adopted: %s' % (account.id, why))
            return
        self.key_restore_done.add(account.id)
        self.private_keys.pop(account.id, None)
        self.resetDecryption(account)
        for viewer in list(self.allViewers()):
            if getattr(viewer, 'account', None) is account:
                try:
                    viewer.load_private_key()
                except Exception:
                    pass
        nc_title = NSLocalizedString("Private key", "System notification title")
        nc_body = NSLocalizedString("The private key of this account was replaced by the one on the server; the previous key %s is kept on this device", "System notification body") % local_id
        NSApp.delegate().gui_notify(nc_title, nc_body, str(account.id))
        self.logKeyStatus(account, 'key adopted from the escrow')

    @objc.python_method
    def reencryptEscrowIfNeeded(self, account):
        """Encrypt the escrow of our key again when it does not open with the
        account password -- changed here, on the web or on another device.

        Only with a password a registration has succeeded with: a password
        typed into the preferences may be wrong, and an escrow encrypted with
        it opens nowhere. Each escrow and password is checked once, since
        decrypting is not free and reloads are frequent.
        """
        if not pgp_messaging_possible(account):
            return
        password = (account.auth.password or '').strip()
        if not password or self.accepted_passwords.get(account.id) != password:
            return
        if not self._keyStorageAnswered(account):
            return      # not answered yet; the escrow pass checks again
        if not (account.sms.private_key and os.path.exists(account.sms.private_key)):
            return
        record = read_escrow(account)
        if record is None:
            return      # nothing escrowed: repairMissingEscrow writes it
        import hashlib
        signature = (hashlib.sha256(password.encode()).hexdigest(),
                     str(record.get('timestamp')), len(record.get('private_key') or ''))
        if self.password_checked.get(account.id) == signature:
            return
        self.password_checked[account.id] = signature
        reencrypt_escrow(account)

    @objc.python_method
    def restorePrivateKeyFromStorage(self, account):
        """Adopt the keypair escrowed in the account storage when this device has none.

        Runs on every escrow pass, which can be several times per sign-in,
        so both outcomes are latched: success needs no repeat, and a failure
        keyed on the blob it failed against must not produce an identical
        complaint per reload. The key includes the password length so that
        correcting the password retries at once.
        """
        if account.id in self.key_restore_done:
            return
        if account.sms.private_key and os.path.exists(account.sms.private_key):
            return

        record = read_escrow(account)
        if record is None:
            return

        password = (account.auth.password or '').strip()
        signature = '%s#%s#%d#%d' % (account.id, record.get('timestamp', '?'),
                                     len(record.get('private_key') or ''), len(password))
        if self.key_restore_failed.get(account.id) == signature:
            return

        restored, reason = restore_from_storage(account)
        if restored:
            self.key_restore_done.add(account.id)
            self.private_keys.pop(account.id, None)   # drop the cached miss
            self.resetDecryption(account)
            nc_title = NSLocalizedString("Private key", "System notification title")
            nc_body = NSLocalizedString("The private key of this account was restored from the server", "System notification body")
            NSApp.delegate().gui_notify(nc_title, nc_body, str(account.id))
        elif reason:
            self.key_restore_failed[account.id] = signature
            BlinkLogger().log_info('Key escrow: not restoring for %s -- %s' % (account.id, reason))

    @objc.python_method
    def _NH_CFGSettingsObjectDidChange(self, account, data):
        if isinstance(account, (Account, BonjourAccount)) and 'sms.private_key' in data.modified:
            # another key: what the old one could not open may open now
            self.private_keys.pop(account.id, None)
            self.resetDecryption(account)
        if isinstance(account, Account):
            if 'auth.password' in data.modified:
                self.accepted_passwords.pop(account.id, None)
                if pgp_messaging_possible(account):
                    self.password_changed.add(account.id)
                    BlinkLogger().log_info('Key escrow: the password of %s changed, the escrow is encrypted with it '
                                           'once a registration succeeds with it' % account.id)

            if 'sms.history_token' in data.modified:
                if account.sms.history_token:
                    BlinkLogger().log_info("Sync token for account %s has been updated" % account.id)
                    self.syncConversations(account)
                else:
                    BlinkLogger().log_info("Sync token for account %s has been removed" % account.id)
                    account.sms.history_last_id = None
                    account.sms.history_last_id_timestamp = None
                    account.sms.enable_replication = False
                    account.save()

            if 'sms.history_url' in data.modified:
                if account.sms.history_url:
                    BlinkLogger().log_info("Sync url for account %s has been updated: %s" % (account.id, account.sms.history_url))
                else:
                    account.sms.history_last_id = None
                    account.sms.history_last_id_timestamp = None
                    account.sms.history_token = None
                    account.sms.enable_replication = False
                    account.save()

            if 'sms.enable_replication' in data.modified:
                if account.sms.enable_replication:
                    self.requestSyncToken(account)

            # Which messages belong to this application at all changes with
            # this setting: history rows are filed under the account that
            # carried them, and a disabled account's are no longer shown.
            if 'enabled' in data.modified:
                self.accountsDidChange()

    @objc.python_method
    def _NH_SIPApplicationWillEnd(self, sender, data):
        self.quitting = True

    @objc.python_method
    def _NH_SIPAccountDidActivate(self, account, data):
        self.accountsDidChange()
        call_later(2, self.checkKeyStatus, account, 'start')

    @objc.python_method
    def _NH_SIPAccountDidDeactivate(self, account, data):
        self.accountsDidChange()

    @objc.python_method
    def accountsDidChange(self):
        """Bring everything that is scoped by account back into line.

        Reached from three directions for one user action -- the `enabled`
        setting changing, the account activating, the account deactivating
        -- so the first thing it does is ask whether the answer has actually
        moved. Without that, one click in Preferences reloads every open
        transcript two or three times over.

        Also the reason this is on the manager rather than on a window or on
        the message pane: those see one viewer, or the selected one, and a
        conversation sitting in a background tab has to come back correct
        too.
        """
        active = active_account_uris()
        key = None if active is None else tuple(sorted(active))
        if self._active_accounts_seen and key == self._active_account_uris:
            return
        first_look = not self._active_accounts_seen
        SMSWindowManagerClass._active_account_uris = key
        SMSWindowManagerClass._active_accounts_seen = True
        if first_look:
            # Startup. The seeds are about to run for the first time and
            # nothing is open yet, so there is nothing to bring into line.
            return

        BlinkLogger().log_info('Enabled accounts changed to %s; reloading conversations'
                               % (', '.join(key) if key else 'none'))
        self.reloadOpenConversations()
        self.reloadConversationState()

    @objc.python_method
    @run_in_gui_thread
    def reloadOpenConversations(self):
        """Replay every open transcript against the accounts now enabled.

        _restart_history is the reload the category chips already use: it
        empties the transcript, drops the per-page bookkeeping that would
        otherwise make the new page skip rows it thinks are already drawn,
        and fetches the newest page again.
        """
        note = NSLocalizedString("Loading messages...", "Label")
        for viewer in list(self.allViewers()):
            try:
                viewer._restart_history(note)
            except Exception as e:
                BlinkLogger().log_error('Cannot reload the conversation with %s: %s'
                                        % (getattr(viewer, 'remote_uri', '?'), e))

    @objc.python_method
    def _resolvePendingSave(self, msgid):
        """Take a message off the pending gauge when no save will happen.

        Every entry put on the gauge is waiting for a MessageSaved to take
        it off again. The journal path has two ways out that never reach
        add_message -- a trail tick that folds into an existing row, and a
        payload we cannot decode -- and each of those used to leave its
        entry behind for good.
        """
        return self.pendingSaveMessage.pop(msgid, None) is not None

    @objc.python_method
    def _NH_MessageSaved(self, sender, data):
        """Report progress when the gauge moves, and only then.

        Every add_message in the application posts this, including the
        thousands a bulk journal apply writes, and those were never on the
        gauge. The old code let them all fall through to the modulo test
        against an unchanged number: with a few stale entries stuck on the
        gauge at a multiple of ten, every unrelated save reprinted the same
        line -- forty pending, forty pending, forty pending -- while the
        journal was busy doing something else entirely.
        """
        if not self.pendingSaveMessage.pop(data.msgid, None):
            return                      # not ours to count; nothing has moved

        remaining_messages = len(self.pendingSaveMessage)
        if remaining_messages == 0:
            self._pending_save_logged = None
            #BlinkLogger().log_info('Sync conversations completed')
            return

        if remaining_messages > 1000:
            step = 1000
        elif remaining_messages > 100:
            step = 100
        else:
            step = 10

        if remaining_messages % step:
            return
        if remaining_messages == self._pending_save_logged:
            return

        self._pending_save_logged = remaining_messages
        BlinkLogger().log_info('%d pending history messages' % remaining_messages)

    @objc.python_method
    def _NH_SIPAccountRegistrationDidSucceed(self, account, data):
        # BlinkLogger().log_info('startup: SMSWindowManager._NH_SIPAccountRegistrationDidSucceed enter (%s)' % account.id)
        if account is not BonjourAccount():
            self.registered_accounts.add(account.id)
            call_later(10, self.syncConversations, account)
            if self.server_key_state.get(account.id, 'unknown') in ('unknown', 'failed'):
                self.checkKeyStatus(account, 'registration')
            password = (account.auth.password or '').strip()
            if self.accepted_passwords.get(account.id) != password:
                # the first success with this password: the server accepts it
                self.accepted_passwords[account.id] = password
                if account.id in self.password_changed:
                    self.password_changed.discard(account.id)
                    BlinkLogger().log_info('Key escrow: the server accepted the new password of %s' % account.id)
                self.suppressAddressbookNotifications()
                try:
                    self.reencryptEscrowIfNeeded(account)
                except Exception as e:
                    BlinkLogger().log_error('Key escrow password check failed for %s: %s' % (account.id, e))
                finally:
                    self.resumeAddressbookNotifications()
        # BlinkLogger().log_info('startup: SMSWindowManager._NH_SIPAccountRegistrationDidSucceed exit')


    @objc.python_method
    def requestSyncToken(self, account):
        if not account.sms.enable_replication:
            BlinkLogger().log_info('Sync conversations is disabled for account %s' % account.id)
            return

        self.requestApiToken(account, 'history sync')

    @objc.python_method
    def requestApiToken(self, account, reason=''):
        """Ask the server for this account's API token.

        Deliberately not gated on enable_replication, and deliberately
        not the same thing as requestSyncToken: the token is no longer
        only the journal's credential. File uploads present it too, and
        an account that has replication switched off still has to be able
        to send a file.

        At most one request per account per TOKEN_REQUEST_INTERVAL. Two
        different failures now ask for a refresh -- a rejected journal
        page and a rejected upload -- and several uploads can be refused
        in the same second; without this each one would send its own
        request and each answer would restart a journal sync.
        """
        last = self._token_requested_at.get(account.id, 0)
        now = time.time()
        if now - last < self.TOKEN_REQUEST_INTERVAL:
            BlinkLogger().log_debug('An API token for %s was requested %.0fs ago; not asking again'
                                    % (account.id, now - last))
            return False
        self._token_requested_at[account.id] = now
        BlinkLogger().log_info('Requesting an API token for %s%s'
                               % (account.id, (' (%s)' % reason) if reason else ''))
        # who we are: the server records the devices that use the account (SylkServer devices.py)
        from AccountStorage import device_headers
        self.sendMessage(account, 'I need a token', 'application/sylk-api-token',
                         extra_headers=[Header(name, value) for name, value in device_headers(http=False).items()])
        return True

    @objc.python_method
    @run_in_green_thread
    def sendMessage(self, account, content, content_type, recipient=None, extra_headers=None, observer=None):
        """Send a request; True when it went out. An observer, if given, gets
        the SIPMessageDidSucceed/DidFail of it."""
        # tls_name must be carried into the lookup: without it the route is
        # verified against the DNS-resolved name rather than the account's
        # configured TLS name, so an account whose proxy answers under a
        # different identity fails certificate verification and the request
        # is never delivered. Every other lookup_sip_proxy call site in the
        # app passes it; this one did not, which is why token requests over
        # TLS silently never arrived and history sync stayed stuck on 401.
        tls_name = account.sip.tls_name or account.id.domain
        if account.sip.outbound_proxy is not None:
            proxy = account.sip.outbound_proxy
            uri = SIPURI(host=proxy.host, port=proxy.port, parameters={'transport': proxy.transport})
            tls_name = account.sip.tls_name or proxy.host
            BlinkLogger().log_info("Starting DNS lookup via proxy %s" % uri)
        elif account.sip.always_use_my_proxy:
            uri = SIPURI(host=account.id.domain)
            tls_name = account.sip.tls_name or account.id.domain
            BlinkLogger().log_info("Starting DNS lookup via proxy of account %s" % account.id)
        else:
            uri = SIPURI.parse('sip:%s' % account.id)

        settings = SIPSimpleSettings()
        lookup = DNSLookup()

        BlinkLogger().log_info('Sending %s for %s: uri=%s account.sip.tls_name=%r using tls_name=%r'
                              % (content_type, account.id, uri, account.sip.tls_name, tls_name))

        try:
           routes = lookup.lookup_sip_proxy(uri, settings.sip.transport_list, tls_name=tls_name).wait()
        except DNSLookupError as e:
           BlinkLogger().log_info('DNS Lookup error for %s request: %s' % (content_type, str(e)))
           if observer is not None:
               observer.reason = 'DNS lookup error: %s' % e
           return False
        else:
            if not routes:
               BlinkLogger().log_info('DNS Lookup failed for %s request, no routes found' % content_type)
               if observer is not None:
                   observer.reason = 'no SIP route'
               return False

            route = routes[0]
            BlinkLogger().log_info('Sending %s message to %s' % (content_type, route.uri))
            from_uri = SIPURI.parse('sip:%s' % account.id)
            if recipient:
                to_uri = SIPURI.parse('sip:%s' % recipient)
            else:
                to_uri = SIPURI.parse('sip:%s' % account.id)

            message_request = Message(FromHeader(from_uri), ToHeader(to_uri), RouteHeader(route.uri), content_type, content.encode(), credentials=account.credentials, extra_headers=extra_headers or [])
            if observer is not None:
                NotificationCenter().add_observer(observer, sender=message_request)

            message_request.send()
            return True

    @objc.python_method
    @run_in_thread('sms_sync')
    def request_token(self, account):
        """A journal page was refused. Drop the sync guard and ask again.

        The guard is released here because the sync that held it has just
        given up half way; nothing else will release it, and until it is
        gone the retry cannot start.
        """
        BlinkLogger().log_info('Request another token...')
        try:
           del self.syncConversationsInProgress[account.id]
        except KeyError:
           pass
        self.requestSyncToken(account)

    @objc.python_method
    def requestUploadToken(self, account):
        """An upload was refused with 401. Ask for a token, and only that.

        Nothing to do with journal sync: this must not touch its guard,
        because a sync may well be running normally at the time, and
        deleting the guard under it lets a second one start alongside.
        """
        self.requestApiToken(account, 'a rejected upload')
                   
    # Per account, when an API token was last asked for. Class level like
    # everything else here -- there is one window manager.
    _token_requested_at = {}
    TOKEN_REQUEST_INTERVAL = 30.0

    MAX_JOURNAL_PAGES = 200

    # How far back a first sync reaches, in years, when there is no cursor.
    #
    # The storage layer applies `now() - 3 days` when a request carries
    # neither a message id nor a `since` (storage.py, CassandraMessageStorage
    # .__getitem__). Measured against an account with ~10000 entries: 1006
    # came back, and the next request -- made from the newest id on that page,
    # since a path cursor only moves forward -- correctly returned nothing.
    # The older entries were never unreachable, they were never asked for.
    #
    # Five years rather than the epoch, matching what sylk mobile asks for in
    # requestSyncConversations: wide enough for any real account history, and
    # a bounded date the server can answer from an index rather than a
    # sentinel that asks it to consider every row it has ever stored.
    #
    # This needs the matching SylkServer fix: /messages/history did not read
    # `since` from the query string at all, so the storage layer's third key
    # element was absent and defaulted to None. Against an unpatched server
    # the parameter is ignored and the three-day window still applies.
    JOURNAL_SINCE_YEARS = 5
    # how often to report progress while grinding through a cached page
    JOURNAL_PROGRESS_EVERY = 250
    # seconds to pause every JOURNAL_PROGRESS_EVERY entries, so the GUI and
    # the DB queue get air while a large page is applied
    JOURNAL_THROTTLE = 0.05
    # fewer senders than this in one offline batch -> a named banner each;
    # this many or more -> a single "from N contacts" banner
    NAMED_OFFLINE_NOTIFICATION_LIMIT = 4

    @objc.python_method
    def journalDirectory(self, account):
        path = ApplicationData.get('journal/%s' % account.id)
        makedirs(path)
        return path

    @objc.python_method
    def firstSyncMarker(self, account):
        return os.path.join(self.journalDirectory(account), self.FIRST_SYNC_MARKER)

    @objc.python_method
    def first_sync_pending(self, account):
        """Whether a first sync of this account is in progress (or was interrupted)."""
        return os.path.exists(os.path.join(ApplicationData.get('journal/%s' % account.id), self.FIRST_SYNC_MARKER))

    @objc.python_method
    def _syncLog(self, account=None):
        """For a line about one journal entry: log_debug while a journal is
        being applied by this thread, or while a first sync of the account (any
        account when None) is; log_info otherwise (the same thing arriving
        live). A line per entry buries everything else; the Activity log keeps
        the summaries (_logJournalSummary has the counts) and the errors."""
        if self._inJournalBulk():
            return BlinkLogger().log_debug
        accounts = _history_module.first_sync_accounts
        quiet = bool(accounts) if account is None else getattr(account, 'id', None) in accounts
        return BlinkLogger().log_debug if quiet else BlinkLogger().log_info

    @objc.python_method
    def journalSinceWindow(self, when=None):
        """The `since` a cursor-less sync asks from, as an ISO timestamp:
        `when` (a naive UTC datetime), by default JOURNAL_SINCE_YEARS ago.

        Shaped like the timestamps the websocket clients send (a JavaScript
        Date through JSON), because that is the format the storage layer has
        always been fed.
        """
        if when is None:
            when = datetime.datetime.utcnow() - datetime.timedelta(days=365 * self.JOURNAL_SINCE_YEARS)
        return when.isoformat(timespec='milliseconds') + 'Z'

    @objc.python_method
    def _journalFileName(self, messages):
        """Sortable file name: the page's last timestamp, then its last id.

        Cached pages are applied in sorted order, so the name has to sort
        chronologically. ISO timestamps do, once punctuation is flattened.
        """
        last = messages[-1]
        stamp = re.sub(r'[^0-9A-Za-z]', '-', str(last.get('timestamp') or '')) or 'unknown'
        # the number of entries at the end, so the import knows its total
        # without opening every page first (see _journalPageCount)
        return '%s-%s__n%d.json' % (stamp, last.get('message_id') or 'page', len(messages))

    @objc.python_method
    def _journalPageCount(self, directory, name):
        """The number of entries of a cached page: from its name, or (a page cached
        by an earlier version) by reading it."""
        match = re.search(r'__n(\d+)\.json$', name)
        if match:
            return int(match.group(1))
        try:
            with open(os.path.join(directory, name)) as f:
                return len(json.load(f).get('messages') or [])
        except Exception:
            return 0

    # Progress for the strip at the bottom of the contact list (JournalProgressStrip)
    JOURNAL_PROGRESS_INTERVAL = 0.25    # seconds between progress notifications
    _journal_progress_posted = 0.0
    _journal_apply_progress = None      # (account, entries applied before this page, total) during the import

    @objc.python_method
    def _journalProgress(self, account, phase, done=None, total=None, force=False):
        """'download' or 'apply', done of total entries (total None: not known), then 'done'."""
        now = time.monotonic()
        if not force and phase != 'done' and now - self._journal_progress_posted < self.JOURNAL_PROGRESS_INTERVAL:
            return
        self._journal_progress_posted = now
        self.notification_center.post_notification('BlinkJournalProgress', sender=account,
                                                   data=NotificationData(phase=phase, done=done, total=total))

    @objc.python_method
    def _fetchJournalPage(self, account, url):
        """GET one journal page. Returns (messages, status): ok / auth / error.
        self._journal_remaining is set from X-Sylk-Journal-Remaining (None when the server does not send it)."""
        self._journal_remaining = None
        req = urllib.request.Request(url, method="GET")
        req.add_header('Authorization', 'Apikey %s' % account.sms.history_token)
        from AccountStorage import device_headers
        for name, value in device_headers().items():
            req.add_header(name, value)
        # Journal pages are JSON with the same handful of keys repeated
        # thousands of times, so they compress hard. urllib does not ask for
        # this on its own and does not decompress it either, which is why a
        # first sync moved 31.8 MB in the clear -- the download became the
        # whole cost of the sync once the apply stopped being slow.
        req.add_header('Accept-Encoding', 'gzip')
        try:
            raw_response = urllib.request.urlopen(req, timeout=20)
        except (urllib.error.URLError, ConnectionRefusedError, TimeoutError,
                socket.timeout, RemoteDisconnected) as e:
            BlinkLogger().log_info('SylkServer connection error for %s: %s' % (url, str(e)))
            if getattr(e, 'code', None) == 401:
                return None, 'auth'
            return None, 'error'

        try:
            raw = raw_response.read()
            transferred = len(raw)
            # A server that ignores Accept-Encoding sends plain bytes and no
            # Content-Encoding, so this stays correct either way.
            if (raw_response.headers.get('Content-Encoding') or '').lower() == 'gzip':
                raw = gzip.decompress(raw)
            raw_data = raw.decode(errors='replace').replace('\\/', '/')
            try:
                json_data = json.loads(raw_data)
            except ValueError:
                # Say what came back instead of only the parser's complaint:
                # an HTML page here means the URL is answered by something
                # other than the journal (a proxy, a web root, a login page).
                content_type = raw_response.headers.get('Content-Type') or '?'
                title = re.search(r'<title[^>]*>(.*?)</title>', raw_data, re.I | re.S)
                detail = ('title %r' % title.group(1).strip()[:80]) if title else repr(raw_data[:80])
                BlinkLogger().log_error('Journal response from %s is not JSON: HTTP %s, %d bytes of %s, %s'
                                        % (url, raw_response.status, len(raw), content_type, detail))
                return None, 'error'
            try:
                self._journal_remaining = int(raw_response.headers.get('X-Sylk-Journal-Remaining'))
            except (TypeError, ValueError):
                self._journal_remaining = None
        except Exception as e:
            BlinkLogger().log_error('Error reading SylkServer response from %s: %s' % (url, str(e)))
            return None, 'error'

        messages = json_data.get('messages') or []
        if transferred < len(raw_data):
            size = '%d bytes over the wire, %d decompressed' % (transferred, len(raw_data))
        else:
            size = '%d bytes, not compressed' % transferred
        BlinkLogger().log_info('Fetched %d journal entries for %s from %s (%s)'
                               % (len(messages), account.id, url, size))
        return messages, 'ok'

    @objc.python_method
    def _downloadJournal(self, account, directory=None, since=None):
        """Stage 1: page through the server journal, caching each page on disc.

        directory: where the pages go (the journal directory of the account,
        the snapshot directory in a first sync); since: the naive UTC datetime
        a cursor-less download asks from (JOURNAL_SINCE_YEARS ago when None).

        Nothing is processed here -- no DB writes, no GUI work, no per-entry
        logging -- so the download runs at network speed. The stored cursor
        advances only once a page is safely written, so an interruption costs
        at most the page in flight rather than the whole journal.
        """
        if directory is None:
            directory = self.journalDirectory(account)
        base_url = account.sms.history_url.replace("@", "%40")
        pages = 0
        entries = 0

        # what a quit left half written
        for name in os.listdir(directory):
            if name.endswith('.part'):
                try:
                    os.unlink(os.path.join(directory, name))
                except OSError:
                    pass

        # what an earlier, interrupted run cached counts as downloaded
        cached = sum(self._journalPageCount(directory, name) for name in os.listdir(directory) if name.endswith('.json'))
        expected = None         # entries the server has after the cursor, from the first page
        self._journalProgress(account, 'download', cached, None, force=True)

        while pages < self.MAX_JOURNAL_PAGES:
            if self.quitting:
                BlinkLogger().log_info('Journal download for %s interrupted by quitting after %d page(s); '
                                       'the cached pages are kept and the download resumes at the next start'
                                       % (account.id, pages))
                raise JournalInterrupted()
            cursor = account.sms.history_last_id
            if cursor:
                url = "%s/%s" % (base_url, cursor)
            else:
                url = "%s?since=%s" % (base_url, self.journalSinceWindow(since))
            BlinkLogger().log_debug('Sync conversations from %s' % url)

            messages, status = self._fetchJournalPage(account, url)

            if status == 'auth':
                BlinkLogger().log_info('History token rejected for %s (401), requesting a new one in 30s' % account.id)
                reactor.callLater(30, self.request_token, account)
                return pages, entries, False
            if status != 'ok':
                BlinkLogger().log_info('Journal download for %s stopped after %d page(s): the last '
                                       'request to %s failed' % (account.id, pages, url))
                return pages, entries, False
            if not messages:
                return pages, entries, True
            if self.quitting:
                # the page in flight is dropped, the cursor did not move past it
                continue

            name = self._journalFileName(messages)
            path = os.path.join(directory, name)
            try:
                # Written aside and renamed: a quit in the middle of the write
                # leaves a .part, never a truncated page that would fail to
                # parse and be taken for applied.
                with open(path + '.part', 'w') as f:
                    # Store the cursor as it stood BEFORE this page: the apply
                    # stage needs it to tell a first-ever backfill (persist
                    # only) from a catch-up (present in the GUI), and by then
                    # the account cursor has advanced past every cached page.
                    json.dump({'cursor': cursor or '', 'messages': messages}, f)
                os.replace(path + '.part', path)
            except Exception as e:
                BlinkLogger().log_error('Cannot write journal file %s: %s' % (path, e))
                return pages, entries, False

            pages += 1
            entries += len(messages)
            BlinkLogger().log_info('Cached journal page %s (%d entries)' % (name, len(messages)))
            if expected is None:
                remaining = getattr(self, '_journal_remaining', None)
                expected = remaining if remaining else 0      # 0: an older server, the total is not known
            self._journalProgress(account, 'download', cached + entries,
                                  cached + max(expected, entries) if expected else None)

            last_message_id = messages[-1].get('message_id')
            if last_message_id:
                account.sms.history_last_id = last_message_id
                account.sms.history_last_id_timestamp = messages[-1].get('timestamp') or None
                account.save()
        BlinkLogger().log_error('Journal download for %s hit the %d page cap; more may remain'
                                % (account.id, self.MAX_JOURNAL_PAGES))
        return pages, entries, False

    @objc.python_method
    def _applyCachedJournals(self, account, first_sync=False):
        """Stage 2: apply cached pages oldest to newest, one file at a time.

        Each file is deleted once applied, so an interrupted run resumes with
        whatever is left instead of starting over.
        """
        directory = self.journalDirectory(account)
        try:
            names = sorted(n for n in os.listdir(directory) if n.endswith('.json'))
        except OSError as e:
            BlinkLogger().log_error('Cannot list journal directory %s: %s' % (directory, e))
            return False

        if not names:
            return True

        BlinkLogger().log_info('Applying %d cached journal pages for %s%s'
                               % (len(names), account.id, ' (first sync)' if first_sync else ''))
        all_contacts = set()
        all_incoming = {}

        total = sum(self._journalPageCount(directory, name) for name in names)
        self._journal_apply_progress = (account, 0, total)
        self._journalProgress(account, 'apply', 0, total, force=True)
        self._journalBulkBegin()
        if first_sync:
            _history_module.first_sync_accounts.add(account.id)
        try:
            try:
                complete = self._applyJournalFiles(account, directory, names, all_contacts, all_incoming,
                                                   first_sync=first_sync)
            finally:
                self._journalBulkEnd()
                self._journal_apply_progress = None

            # On a quit the receipts and the rest of the finish are dropped; the
            # pages not yet applied are applied at the next start.
            self._finishJournalApply(account, all_contacts, all_incoming)
        finally:
            _history_module.first_sync_accounts.discard(account.id)
        return complete

    @objc.python_method
    def _applyJournalFiles(self, account, directory, names, all_contacts, all_incoming,
                           first_sync=False):
        """Apply the pages in order; True when every one was applied.

        A page is deleted only once applied. One that raised is kept and tried
        again at the next sync, and after MAX_JOURNAL_PAGE_ATTEMPTS moved to
        failed/. On a quit (JournalInterrupted) the page being applied is kept
        as it is, not counted as an attempt, and the exception propagates."""
        complete = True
        for index, name in enumerate(names, 1):
            if self.quitting:
                BlinkLogger().log_info('Journal apply for %s interrupted by quitting before page %d/%d; '
                                       'the rest is applied at the next start' % (account.id, index, len(names)))
                raise JournalInterrupted()
            path = os.path.join(directory, name)
            payload = None
            try:
                with open(path) as f:
                    payload = json.load(f)
                messages = payload.get('messages') or []
                # Every page of a first sync is a first-sync page, also the
                # pages after the first, whose stored cursor is set, and the
                # pages of a first sync resumed after a restart.
                cursor = None if first_sync else (payload.get('cursor') or None)
                BlinkLogger().log_info('Applying journal %d/%d: %s (%d entries)'
                                       % (index, len(names), name, len(messages)))
                # The banner counter is handed in rather than merged
                # afterwards: a conversation-read marker cancels the count
                # for its contact as it is applied, and a read that lands
                # in a later page than the messages it covers has to be
                # able to cancel what an earlier page raised.
                _, contacts, _, summary, unhandled = self._applyJournalEntries(
                    account, messages, cursor, label=name, first_sync=first_sync or not cursor,
                    incoming=all_incoming)
                all_contacts |= contacts
                self._logJournalSummary(account, summary, unhandled=unhandled)
                if self._journal_apply_progress is not None:
                    progress_account, base, total = self._journal_apply_progress
                    self._journal_apply_progress = (progress_account, base + len(messages), total)
            except JournalInterrupted:
                BlinkLogger().log_info('Journal apply for %s interrupted by quitting in page %s; '
                                       'the page is kept and applied again at the next start' % (account.id, name))
                raise
            except Exception as e:
                complete = False
                BlinkLogger().log_error('Error applying journal %s: %s' % (name, e))
                import traceback
                traceback.print_exc()
                self._journalPageFailed(account, directory, name, payload)
                continue
            try:
                os.unlink(path)
            except OSError as e:
                BlinkLogger().log_error('Cannot delete applied journal %s: %s' % (path, e))
        return complete

    @objc.python_method
    def _journalPageFailed(self, account, directory, name, payload):
        path = os.path.join(directory, name)
        if not isinstance(payload, dict):
            attempts = self.MAX_JOURNAL_PAGE_ATTEMPTS       # unreadable: no point in trying again
        else:
            attempts = int(payload.get('attempts') or 0) + 1
        if attempts >= self.MAX_JOURNAL_PAGE_ATTEMPTS:
            failed = os.path.join(directory, 'failed')
            try:
                makedirs(failed)
                os.replace(path, os.path.join(failed, name))
                BlinkLogger().log_error('Journal page %s of %s failed %d time(s), moved to %s'
                                        % (name, account.id, attempts, failed))
            except OSError as e:
                BlinkLogger().log_error('Cannot move the failed journal page %s: %s' % (path, e))
            return
        payload['attempts'] = attempts
        try:
            with open(path + '.part', 'w') as f:
                json.dump(payload, f)
            os.replace(path + '.part', path)
        except Exception as e:
            BlinkLogger().log_error('Cannot update journal page %s: %s' % (path, e))
            return
        BlinkLogger().log_info('Journal page %s of %s kept, it is tried again at the next sync (attempt %d of %d)'
                               % (name, account.id, attempts, self.MAX_JOURNAL_PAGE_ATTEMPTS))

    @objc.python_method
    def _applyJournalEntries(self, account, messages, cursor, label='', first_sync=False,
                             incoming=None, snapshot=None, progress=True):
        """Dispatch one cached journal page. No network, no file I/O.

        `cursor` is the sync cursor as it stood before this page was
        downloaded; syncIncoming/OutgoingMessage use it to tell a first-ever
        backfill from a catch-up.

        `incoming` is the run's banner counter. Shared across the pages of
        one run so that entries and the conversation-read markers that
        cancel them keep their journal order regardless of which page each
        of them landed in.

        `snapshot`: the read points ({conversation: naive UTC datetime}) of a
        first sync, which applies the journal as a snapshot: every message is
        inserted with its final state, the events (receipts, reads, removals,
        bulk deletes, public keys) are skipped, nothing is counted for a badge
        or a banner, and the order of the entries does not matter.
        `progress`: whether to move the import progress (_journal_apply_progress).
        """
        sync_contacts = set()
        sync_incoming = incoming if incoming is not None else {}
        sync_summary = {}
        sync_unhandled = {}
        last_message_id = None
        skipped_imdn = 0
        skipped_snapshot = 0
        # what a first sync applies is logged per entry at debug level only
        log_progress = BlinkLogger().log_debug if snapshot is not None else BlinkLogger().log_info

        total = len(messages)
        started = datetime.datetime.now()
        # The rate is measured over the LAST chunk and with the throttle
        # taken out of it. Reporting i/elapsed instead had two faults that
        # compounded: it was a cumulative average, so the first sample was
        # a meaningless 75000/s and every later one was dragged towards it
        # rather than saying how fast the apply was going NOW; and elapsed
        # included the deliberate sleep between chunks, which at 0.05s per
        # 250 entries is most of the wall clock on a page this quick -- so
        # the figure was mostly measuring the pause, not the work.
        slept = 0.0
        window_start = started
        window_from = 0
        i = 0
        for msg in messages:
            #BlinkLogger().log_info('Process journal %d: %s' % (i, msg['timestamp']))
            if self.quitting:
                raise JournalInterrupted()
            i = i + 1
            if progress and self._journal_apply_progress is not None:
                progress_account, base, progress_total = self._journal_apply_progress
                self._journalProgress(progress_account, 'apply', base + i, progress_total)

            if total and (i % self.JOURNAL_PROGRESS_EVERY == 0 or i == total):
                now = datetime.datetime.now()
                window = (now - window_start).total_seconds()
                working = max((now - started).total_seconds() - slept, 0.0)
                rate = ((i - window_from) / window) if window > 0.001 else None
                overall = (i / working) if working > 0.001 else None
                if overall and i < total:
                    left = '  %.0fs left' % ((total - i) / overall)
                else:
                    left = ''
                log_progress(
                    'Journal %s: %d/%d (%d%%) %s entries/s, %.1fs working%s'
                    % (label or 'page', i, total, (100 * i) // total,
                       ('%.0f' % rate) if rate else '-', working, left))
                time.sleep(self.JOURNAL_THROTTLE)
                # Measured after the sleep, so the next window contains
                # none of it -- and so an overrun by the scheduler is
                # excluded exactly rather than assumed to be 0.05s.
                after = datetime.datetime.now()
                slept += (after - now).total_seconds()
                window_start = after
                window_from = i
            try:
                content_type = msg['content_type']
                last_message_id = msg['message_id']

                summary_contact = msg.get('contact') or '(no contact)'
                per_contact = sync_summary.setdefault(summary_contact, {})
                per_contact[content_type] = per_contact.get(content_type, 0) + 1

                if snapshot is not None:
                    if self.journalSnapshotSkipped(content_type):
                        # an event: what it acted on is in the journal with its final state
                        skipped_snapshot += 1
                        continue
                    if msg.get('direction') == 'incoming' and (
                            content_type.startswith('text/')
                            or content_type in (LOCATION_CONTENT_TYPE, LEGACY_LOCATION_CONTENT_TYPE)
                            or content_type in FILE_TRANSFER_CONTENT_TYPES):
                        sync_contacts.add(msg['contact'])
                        self._snapshotIncomingMessage(account, msg, snapshot)
                        continue
                    # outgoing messages (persisted with their state, no cursor),
                    # call records and unknown types: as in any sync

                if content_type == 'application/sylk-conversation-remove':
                    BlinkLogger().log_debug('Remove conversation with %s' % msg['content'])
                    # The entry's own timestamp is when the removal was
                    # PERFORMED, which is the floor the hiding stops at.
                    self.applyConversationRemoval(account, msg['content'],
                                                  before_time=msg.get('timestamp'))
                elif content_type == 'application/sylk-message-remove':
                    # The id to delete is the TARGET's, and it is in the
                    # payload -- msg['message_id'] is the id of this removal
                    # notice itself, which matches no message and deletes
                    # nothing. Every removal that reached this device by
                    # catch-up rather than live therefore did nothing at all:
                    # the bubble stayed on screen and the row stayed in
                    # history. The live path has always read the payload; this
                    # now reads the same field, and both go through one place
                    # so an open conversation is updated either way.
                    target_id, target_contact = self._parseMessageRemoval(msg.get('content'))
                    if target_id is None:
                        BlinkLogger().log_error('Cannot read the removal carried by journal entry %s'
                                                % msg['message_id'])
                    else:
                        BlinkLogger().log_debug('Remove message %s with %s'
                                                % (target_id, target_contact or msg.get('contact')))
                        self.applyMessageRemoval(account, target_id,
                                                 target_contact or msg.get('contact'))
                elif content_type == MESSAGES_BULK_DELETE_CONTENT_TYPE:
                    self.applyMessagesBulkDelete(account, msg.get('content'), 'from the journal')
                elif content_type == 'message/imdn':
                    if first_sync:
                        # Nothing has ever been synced on this device, so every
                        # message in this journal arrives carrying its own final
                        # state (syncOutgoingMessage reads msg['state'] and
                        # inserts the row already delivered/displayed/failed).
                        # Replaying the receipts on top of that is thousands of
                        # updates that each set a column to what it already
                        # holds -- 2098 of them on one page of a 15-minute
                        # first sync.
                        #
                        # Receipts still matter on every LATER sync: then the
                        # rows are already stored, the client was offline while
                        # the states changed, and the receipt is the only thing
                        # carrying the change.
                        skipped_imdn += 1
                        continue
                    payload = eval(msg['content'])
                    imdn_status = payload['state']
                    imdn_message_id = payload['message_id']
                    status = None
                    if imdn_status == 'delivered':
                        status = MSG_STATE_DELIVERED
                    elif imdn_status == 'displayed':
                        status = MSG_STATE_DISPLAYED
                    elif imdn_status == 'failed':
                        status = MSG_STATE_FAILED
                        
                    if status:
                        #BlinkLogger().log_info('Sync IMDN state %s for message %s' % (status, imdn_message_id))
                        self.pendingSaveMessage[imdn_message_id] = True
                        self.history.update_message_status(imdn_message_id, status)
                elif content_type == 'application/sylk-contact-update':
                    # Retired type. Entries written before the cut stay in the
                    # server journal for ever, so the branch stays for ever
                    # too -- it just does nothing now. The addressbook itself
                    # carries what these used to replicate.
                    pass
                elif content_type == CALL_CONTENT_TYPE:
                    # A call one of our own devices published while this one
                    # was offline. Deliberately NOT skip-journal, unlike the
                    # addressbook tick below: a device that was away is
                    # exactly the device that needs to be told about a call
                    # it never saw.
                    self.handleCallRecord(account, msg['content'],
                                          sender_uri=None,
                                          metadata=msg.get('metadata'))
                elif content_type == STORAGE_CHANGED_CONTENT_TYPE:
                    # Not journalled by the server; a replayed one is stale
                    # anyway -- the startup diff covers what was missed.
                    pass
                elif content_type == AddressbookNotify.CONTENT_TYPE:
                    # Sent with X-Sylk-Skip-Journal, so this should not exist at
                    # all; a replayed one is a stale "refetch now" that would
                    # fire a pointless fetch on every launch.
                    pass
                elif content_type == DATA_EXPORT_CONTENT_TYPE:
                    # The phone does journal its export announcements. A
                    # replayed one points at a server that stopped long ago,
                    # and stored it would be a bubble of PGP armour.
                    pass
                elif content_type == 'application/sylk-conversation-read':
                    # Replayed in order with the messages themselves, so a
                    # conversation read elsewhere after its last message ends
                    # up with a cleared badge, not a stale count.
                    self.applyConversationRead(account, msg['content'])
                    # And with no banner either. The badge was cleared by
                    # applyConversationRead, but the count this page has
                    # been building for the banner is a separate tally --
                    # left alone, the sync ends by announcing messages the
                    # marker has just said were read. This is the ordinary
                    # case, not a corner one: reading a conversation
                    # publishes a marker, so the next sync replays the
                    # messages AND the marker that settled them.
                    read_contact = self._conversationReadContact(msg['content'])
                    # Matched canonically: the marker carries whatever the
                    # device that sent it called the contact, while the
                    # count is keyed by the address on the messages.
                    read_key = self._canonical_uri(read_contact) if read_contact else ''
                    for counted in [uri for uri in sync_incoming
                                    if read_key and self._canonical_uri(uri) == read_key]:
                        del sync_incoming[counted]
                        BlinkLogger().log_debug(
                            'Journal: %s was read, dropping its pending banner count'
                            % counted)
                elif content_type == 'text/pgp-public-key':
                    uri = msg['contact']
                    if msg.get('direction') == 'outgoing':
                        # Our own key, sent from some device to this contact.
                        # msg['contact'] is the recipient, so importing would
                        # overwrite their key with ours -- see the live path.
                        BlinkLogger().log_debug(
                            u'Skipping our own public key sent to %s' % uri)
                        continue
                    self._syncLog(account)(u"Public key from %s received" % (uri))
                    content = (msg['content'] or '').encode()

                    if AccountManager().has_account(uri):
                        BlinkLogger().log_debug(u"Public key save skipped for own accounts")
                        continue

                    public_key = ''
                    start_public = False

                    for l in content.decode().split("\n"):
                        if l == "-----BEGIN PGP PUBLIC KEY BLOCK-----":
                            start_public = True

                        if l == "-----END PGP PUBLIC KEY BLOCK-----":
                            public_key = public_key + l + '\n'
                            start_public = False
                            break

                        if start_public:
                            public_key = public_key + l + '\n'
                    
                    if public_key:
                        self._warn_if_key_mismatched(public_key, uri)
                        public_key_checksum = hashlib.sha1(public_key.encode()).hexdigest()
                        key_file = "%s/%s.pubkey" % (self.keys_path, uri)
                        fd = open(key_file, "wb+")
                        fd.write(public_key.encode())
                        fd.close()
                        #BlinkLogger().log_info(u"Public key for %s was saved to %s" % (uri, key_file))
                        # The banner these three were built for is commented
                        # out below; sender_identity does not exist in this
                        # scope, so building the subtitle raised NameError on
                        # every public key that arrived.
                        self.notification_center.post_notification('PGPPublicKeyReceived', sender=account, data=NotificationData(uri=uri, key=public_key))

                        # an existing contact only: an old journal entry adds nothing to the addressbook
                        self.saveContact(uri, {'public_key': key_file, 'public_key_checksum': public_key_checksum}, create=False)
                    else:
                         BlinkLogger().log_info(u"No public key detected in the payload")

                elif (content_type.startswith('text/')
                        or content_type in (LOCATION_CONTENT_TYPE, LEGACY_LOCATION_CONTENT_TYPE)
                        or content_type in FILE_TRANSFER_CONTENT_TYPES):
                    # application/sylk-location-sharing carries the
                    # one-shot / live / meet coordinate ticks and the
                    # lifecycle signals. application/sylk-message-metadata
                    # is the COMPANION pipeline -- waveforms, reply links,
                    # consumed marks, the note saying which conversation a
                    # call recording belongs in. It once carried locations
                    # too (action='location'); it does not any more, and
                    # nothing arriving on it is a location. Both are
                    # stored like a regular text message here; what each
                    # one IS is decided by the renderer and by
                    # _journal_message_is_notable, not here.
                    if msg['direction'] == 'incoming':
                        sync_contacts.add(msg['contact'])
                        # Counted for the banner, so it must count what the
                        # user would call a message. Every entry, as this
                        # first did, turns one live-location share into
                        # "26 messages received while you were away".
                        try:
                            notable = self._journal_message_is_notable(account, msg)
                        except Exception:
                            notable = False     # never lose the sync over a count
                        # And only what was sent since the application started:
                        # an older message is history, never a banner, also when
                        # it is unread (the badge says so).
                        if notable and message_from_the_past(msg.get('timestamp')):
                            notable = False
                        if notable:
                            sync_incoming[msg['contact']] = \
                                sync_incoming.get(msg['contact'], 0) + 1
                        self.syncIncomingMessage(account, msg, cursor)
                    elif msg['direction'] == 'outgoing':
                        sync_contacts.add(msg['contact'])
                        self.syncOutgoingMessage(account, msg, cursor)
                else:
                    # No branch claims this type -- so it is STORED, not
                    # dropped. A journal entry is the only copy this
                    # device will ever be offered: the server hands it
                    # over once, the cursor moves past it, and it is
                    # never sent again. Discarding one because this build
                    # has no renderer for it means the feature that
                    # understands it later finds nothing to render, and
                    # the only way back is a full resync -- which is
                    # exactly how every recording's waveform was lost.
                    #
                    # Still counted, so the log says what arrived that
                    # nothing yet handles.
                    sync_unhandled[content_type] = sync_unhandled.get(content_type, 0) + 1
                    self._persist_unhandled_journal_message(account, msg)
                    
            except Exception as e:
                BlinkLogger().log_error('Failed to sync message %s' % msg)
                import traceback
                traceback.print_exc()

        elapsed = (datetime.datetime.now() - started).total_seconds()
        working = max(elapsed - slept, 0.0)
        log_progress(
            'Journal %s applied: %d entries in %.1fs (%.1fs working, %.1fs throttled%s)'
            % (label or 'page', total, elapsed, working, slept,
               ', %.0f entries/s' % (total / working) if working > 0.001 else ''))
        if skipped_imdn:
            BlinkLogger().log_info('Journal %s: skipped %d delivery receipt(s) -- on a first sync '
                                   'every message arrives with its own state'
                                   % (label or 'page', skipped_imdn))
        if skipped_snapshot:
            BlinkLogger().log_debug('Journal %s: skipped %d event(s) -- a first sync applies the journal as a snapshot'
                                    % (label or 'page', skipped_snapshot))
        return last_message_id, sync_contacts, sync_incoming, sync_summary, sync_unhandled

    @objc.python_method
    def _finishJournalApply(self, account, sync_contacts, incoming_counts=None):
        # A handful of senders is worth naming: the point of the banner is to
        # tell the user WHO wrote while they were away, and "From 2 contacts"
        # makes them open the app to find out. Past a few, one banner per
        # sender stops being information and becomes a stack of banners, so
        # the consolidated count takes over.
        # Only what the user would call a message. A catch-up can be
        # hundreds of entries -- trail ticks, receipts, reply links, key
        # updates -- and none of them is news. With nothing notable in the
        # batch there is no banner at all, rather than one announcing
        # traffic the user cannot see and did not ask about.
        senders = dict(incoming_counts or {})
        # A conversation the user is looking at right now is not news. Its
        # host cleared the badge as the messages were shown, so a banner
        # would be the only thing left claiming an unread state that no
        # longer exists -- and it would be claiming it about the pane the
        # user is reading.
        for uri in [uri for uri in senders if self._conversationIsOnScreen(account, uri)]:
            BlinkLogger().log_info('No banner for %s: the conversation is on screen' % uri)
            del senders[uri]
        if senders:
            # Exactly what the banner is about to claim. Without it the log
            # holds the per-content-type journal summary and nothing about
            # the number the user actually sees, so a miscount (traffic that
            # should never have been notable) is indistinguishable from a
            # genuine catch-up.
            BlinkLogger().log_info(
                'Unread notification for %s: %d message(s) from %d contact(s) [%s]'
                % (account.id, sum(senders.values()), len(senders),
                   ', '.join('%s=%d' % (uri, count) for uri, count
                             in sorted(senders.items(), key=lambda item: -item[1]))))
        if not senders:
            if sync_contacts:
                BlinkLogger().log_debug('Journal sync carried nothing notable; no banner')
        elif len(senders) < self.NAMED_OFFLINE_NOTIFICATION_LIMIT:
            delegate = NSApp.delegate()
            for uri, count in sorted(senders.items(), key=lambda item: -item[1]):
                nc_title, nc_icon = self.notificationIdentity(uri)
                if count == 1:
                    nc_body = NSLocalizedString("1 message received while you were away", "Label")
                else:
                    nc_body = NSLocalizedString("%d messages received while you were away" % count, "Label")
                delegate.notify_new_message(nc_title, nc_body, None, uri=uri, icon=nc_icon)
        else:
            nc_title = NSLocalizedString("Offline messages received", "Label")
            count = len(senders)
            if count == 1:
                nc_body = NSLocalizedString("From 1 contact", "Label")
            else:
                nc_body = NSLocalizedString("From %d contacts" % count, "Label")
            NSApp.delegate().notify_new_message(nc_title, nc_body)

        # Missing contacts only, never a refile: see addMissingConversationContacts
        self.addMissingConversationContacts(sync_contacts, 'Journal')

        # Post-sync history refresh — limit it to the viewer the
        # user is actually looking at right now. The live path
        # (_presentJournalIncomingMessage -> gotMessage) already
        # appends new messages to every open viewer as the burst
        # is processed, so non-focused tabs aren't going to miss
        # anything — they just don't get a re-render. When the
        # user clicks a stale tab next, replay_history runs as
        # part of the existing chat-view-load flow and the panel
        # catches up.
        #
        # Old behaviour (one scroll_back_in_time per contact in
        # sync_contacts × per viewer) is what stacked thousands
        # of run_in_gui_thread render calls onto the main thread
        # at the tail end of a big sync and pushed the app into
        # a 1–2 minute beachball.
        for window in self.windows:
            if not window.window().isVisible():
                continue
            focused = window.selectedSessionController()
            if focused is None or focused.account != account:
                continue
            if focused.remote_uri in sync_contacts:
                BlinkLogger().log_info('Refresh focused viewer for %s' % focused.remote_uri)
                focused.scroll_back_in_time()

        self.addContactsToMessagesGroup()

        self._flushJournalBulk()

    @objc.python_method
    def _flushJournalBulk(self):
        """Tell the GUI what a bulk apply changed: the conversation order, the
        previews, the badges -- once, not once per message. Called with the
        bulk mode of the calling thread ended."""
        if self._order_changed_during_bulk:
            self._order_changed_during_bulk = False
            self._postConversationOrderChanged(None)

        if self._previews_stale_during_bulk:
            stale = list(self._previews_stale_during_bulk)
            self._previews_stale_during_bulk.clear()
            # A first sync touches every conversation; one full read is
            # cheaper than an IN list naming all of them.
            self.loadMessagePreviews(None if len(stale) > 200 else stale)

        self._flushUnreadChanged()

    # The first sync of an account on this device: the journal is a snapshot.
    #
    # Every message in it has its final state and removed messages are not in
    # it any more, so a first sync only inserts. It is done in two phases: the
    # last JOURNAL_RECENT_DAYS first, after which the client is usable, then
    # the older history in a background thread, paced so that the user does not
    # notice. The rules are the same for every client (Blink Qt's
    # docs/messaging/journal-first-sync.md).
    #
    # Files in journal/<account>/:
    #   first-sync.marker    the recent phase is running
    #   first-sync.date      T0, when the first sync started; kept for ever (receipts)
    #   snapshot/*.json      the pages of the recent days
    #   snapshot/complete    the recent days are downloaded
    #   snapshot/read-points {conversation: read point}
    #   snapshot/backfill    the state of the older phase
    #   snapshot/older/*.json the pages of the older history
    JOURNAL_RECENT_DAYS = 30
    FIRST_SYNC_DATE = 'first-sync.date'
    SNAPSHOT_DIRECTORY = 'snapshot'
    first_sync_dates = {}           # account id -> T0 (naive UTC datetime), or None when there is none
    snapshot_read_points = {}       # account id -> {conversation: read point}, while a first sync runs
    snapshot_unread = {}            # account id -> incoming messages stored unread by a first sync
    snapshot_backlogs = set()       # accounts whose older history is being imported (thread journal-backlog)

    # Pace of the older history: entries per batch, then a pause that is
    # `factor` times the time the batch took, or `fixed` seconds.
    JOURNAL_IMPORT_SPEEDS = {'fast':   (250, 0, 0.05),
                             'normal': (50, 2, 0),
                             'gentle': (20, 6, 0)}
    journal_import_speed_names = [('fast', 'Fast'), ('normal', 'Normal'), ('gentle', 'Gentle'), ('paused', 'Pause')]
    journal_import_speed_descriptions = {'fast': 'Import the older messages as fast as possible',
                                         'normal': 'Import the older messages a third of the time',
                                         'gentle': 'Import the older messages a seventh of the time',
                                         'paused': 'Stop importing the older messages until resumed'}
    JOURNAL_IMPORT_SPEED_FILE = 'journal_import_speed'
    _journal_import_speed = {}      # 'speed': (speed, speed to resume with), read from the file once

    @objc.python_method
    def journalSnapshotSkipped(self, content_type):
        """Whether a first sync skips a journal entry of this type: an event
        whose effect is already in the snapshot, or a key asked from the
        server at the end."""
        return content_type in ('message/imdn',
                                'application/sylk-message-remove',
                                'application/sylk-conversation-remove',
                                MESSAGES_BULK_DELETE_CONTENT_TYPE,
                                'application/sylk-conversation-read',
                                'text/pgp-public-key',
                                'application/sylk-contact-update',
                                STORAGE_CHANGED_CONTENT_TYPE,
                                AddressbookNotify.CONTENT_TYPE,
                                DATA_EXPORT_CONTENT_TYPE)

    # T0 and the receipts

    @objc.python_method
    def firstSyncDate(self, account):
        """When the first sync of the account started on this device (naive
        UTC), or None when this device never did one in this version."""
        try:
            return self.first_sync_dates[account.id]
        except KeyError:
            pass
        when = None
        try:
            with open(os.path.join(ApplicationData.get('journal/%s' % account.id), self.FIRST_SYNC_DATE)) as f:
                when = self._normalized_timestamp(f.read().strip())
        except OSError:
            pass
        self.first_sync_dates[account.id] = when
        return when

    @objc.python_method
    def _recordFirstSyncDate(self, account):
        when = self.firstSyncDate(account)
        if when is not None:
            return when
        when = datetime.datetime.utcnow()
        path = os.path.join(self.journalDirectory(account), self.FIRST_SYNC_DATE)
        try:
            with open(path, 'w') as f:
                f.write(when.isoformat() + 'Z\n')
        except OSError as e:
            BlinkLogger().log_error('Cannot write %s: %s' % (path, e))
        self.first_sync_dates[account.id] = when
        return when

    @objc.python_method
    def receiptAllowed(self, account, timestamp):
        """Whether this device may send a delivery or display receipt for a
        message sent at timestamp: never for one older than its first sync
        minus JOURNAL_RECENT_DAYS. That history is an archive; its senders
        were answered by the devices that were there."""
        if account is None or account is BonjourAccount():
            return True
        started = self.firstSyncDate(account)
        if started is None:
            return True
        when = self._normalized_timestamp(timestamp)
        if when is None:
            return True
        return when >= started - datetime.timedelta(days=self.JOURNAL_RECENT_DAYS)

    # Read points: a conversation is read up to the later of its latest
    # conversation-read marker and the user's latest outgoing message in it

    @objc.python_method
    def snapshotDirectory(self, account, *parts):
        path = os.path.join(self.journalDirectory(account), self.SNAPSHOT_DIRECTORY, *parts)
        makedirs(path)
        return path

    @objc.python_method
    def _snapshotReadPoints(self, directory):
        """The read points of all the pages in directory."""
        points = {}
        answered = ('text/plain', 'text/html') + tuple(FILE_TRANSFER_CONTENT_TYPES)
        for name in sorted(os.listdir(directory)):
            if not name.endswith('.json'):
                continue
            try:
                with open(os.path.join(directory, name)) as f:
                    messages = json.load(f).get('messages') or []
            except Exception as e:
                BlinkLogger().log_error('Cannot read journal page %s for its read points: %s' % (name, e))
                continue
            for msg in messages:
                content_type = msg.get('content_type') or ''
                if content_type == 'application/sylk-conversation-read':
                    contact = self._conversationReadContact(msg.get('content'))
                elif msg.get('direction') == 'outgoing' and content_type in answered:
                    contact = msg.get('contact')
                else:
                    continue
                key = self._canonical_uri(contact) if contact else ''
                when = self._normalized_timestamp(msg.get('timestamp'))
                if key and when is not None and (key not in points or when > points[key]):
                    points[key] = when
        return points

    @staticmethod
    def _mergeReadPoints(*sets):
        merged = {}
        for points in sets:
            for key, when in (points or {}).items():
                if when is not None and (key not in merged or when > merged[key]):
                    merged[key] = when
        return merged

    @objc.python_method
    def _loadReadPoints(self, account):
        path = os.path.join(ApplicationData.get('journal/%s' % account.id), self.SNAPSHOT_DIRECTORY, 'read-points')
        try:
            with open(path) as f:
                stored = json.load(f)
        except (OSError, ValueError):
            return {}
        points = {}
        for key, value in (stored or {}).items():
            when = self._normalized_timestamp(value)
            if when is not None:
                points[key] = when
        return points

    @objc.python_method
    def _saveReadPoints(self, account, points):
        path = os.path.join(self.snapshotDirectory(account), 'read-points')
        try:
            with open(path + '.part', 'w') as f:
                json.dump(dict((key, when.isoformat()) for key, when in points.items()), f)
            os.replace(path + '.part', path)
        except Exception as e:
            BlinkLogger().log_error('Cannot write %s: %s' % (path, e))

    @objc.python_method
    def noteSnapshotRead(self, account, contact):
        """A conversation read (on any device) while a first sync is running
        moves its read point on: what it inserts afterwards is stored read."""
        points = self.snapshot_read_points.get(getattr(account, 'id', None))
        key = self._canonical_uri(contact) if contact else ''
        if points is None or not key:
            return
        now = datetime.datetime.utcnow()
        if key not in points or points[key] < now:
            points[key] = now
            self._saveReadPoints(account, points)
            self._syncLog(account)('First sync of %s: read point of %s moved to %s' % (account.id, key, now.isoformat()))

    @objc.python_method
    def _snapshotIncomingMessage(self, account, msg, points):
        """Insert an incoming message of a first sync, read or unread by its
        conversation's read point. No badge, no banner, no receipt."""
        if msg.get('content_type') == LEGACY_LOCATION_CONTENT_TYPE:
            self.noteCallRecording(account, msg.get('content'))
        if self._isJournalEchoOfOwnTransfer(account, msg):
            return
        self._redirectToRecordingParty(msg)
        BlinkLogger().log_debug(self._describe_journal_message(msg, 'incoming'))

        content = msg['content'] or ''
        if content.startswith('-----BEGIN PGP MESSAGE-----') and content.endswith('-----END PGP MESSAGE-----'):
            encryption = 'pgp_encrypted'
        else:
            encryption = ''

        try:
            notable = self._journal_message_is_notable(account, msg)
        except Exception:
            notable = False
        unread = False
        if notable:
            point = points.get(self._canonical_uri(msg['contact']))
            when = self._normalized_timestamp(msg.get('timestamp'))
            unread = point is None or when is None or when > point
        # An unread message whose sender asked for a display receipt waits
        # for one (sent when it is read here, if receiptAllowed); everything
        # else is settled.
        if unread and 'display' in (msg.get('disposition') or []):
            status = MSG_STATE_DELIVERED
        else:
            status = MSG_STATE_DISPLAYED
        self._persist_journal_message(account, msg, 'incoming', status, encryption,
                                      cpim_from=msg['contact'], cpim_to=str(account.id),
                                      unread=unread)
        if unread:
            self.snapshot_unread[account.id] = self.snapshot_unread.get(account.id, 0) + 1

    @objc.python_method
    def _applySnapshotPages(self, account, directory, names, points, phase, paced=False, page_done=None):
        """Apply the pages (in the order given) as a snapshot; each is deleted
        once applied. Returns (complete, contacts). paced: in batches with
        pauses, at the speed chosen by the user (the older history).
        page_done(name, contacts, entries) after each page."""
        complete = True
        contacts = set()
        applied = 0
        for index, name in enumerate(names, 1):
            if self.quitting:
                raise JournalInterrupted()
            path = os.path.join(directory, name)
            payload = None
            try:
                with open(path) as f:
                    payload = json.load(f)
                messages = payload.get('messages') or []
                page_contacts = set()
                if paced:
                    position = 0
                    while position < len(messages):
                        size, factor, fixed = self._waitForJournalImportSpeed()
                        batch = messages[position:position + size]
                        started = time.monotonic()
                        _, batch_contacts, _, _, _ = self._applyJournalEntries(
                            account, batch, None, label=name, snapshot=points, progress=False)
                        took = time.monotonic() - started
                        page_contacts |= batch_contacts
                        position += len(batch)
                        applied += len(batch)
                        self._backlogProgress(account, 'apply', applied, self._backlog_total.get(account.id))
                        self._journalImportPause(fixed or factor * took)
                else:
                    _, page_contacts, _, _, _ = self._applyJournalEntries(
                        account, messages, None, label=name, snapshot=points)
                    applied += len(messages)
                    if self._journal_apply_progress is not None:
                        progress_account, base, total = self._journal_apply_progress
                        self._journal_apply_progress = (progress_account, base + len(messages), total)
                contacts |= page_contacts
                self._syncLog(account)('First sync of %s: snapshot page %s applied (%s, %d/%d, %d entries)'
                                       % (account.id, name, phase, index, len(names), len(messages)))
            except JournalInterrupted:
                BlinkLogger().log_info('First sync of %s interrupted by quitting in page %s; '
                                       'the page is kept and applied again at the next start' % (account.id, name))
                raise
            except Exception as e:
                complete = False
                BlinkLogger().log_error('Error applying journal %s: %s' % (name, e))
                import traceback
                traceback.print_exc()
                self._journalPageFailed(account, directory, name, payload)
                continue
            try:
                os.unlink(path)
            except OSError as e:
                BlinkLogger().log_error('Cannot delete applied journal %s: %s' % (path, e))
            if page_done is not None:
                page_done(name, page_contacts, len(messages))
            # the contact list and an open conversation, once per page
            self._journalBulkEnd()
            try:
                self._flushJournalBulk()
            finally:
                self._journalBulkBegin()
        return complete, contacts

    # Phase 1: the recent days

    @objc.python_method
    def _firstSyncRecent(self, account, resumed):
        """Download the journal since T0 - JOURNAL_RECENT_DAYS, apply it newest
        first as a snapshot and finish the first sync. True when it is done."""
        first = self._recordFirstSyncDate(account)     # T0 of the receipts: the first one ever
        # This run's start, from the marker: a first sync done again (the
        # cursor was reset) reaches back from now, not from the first one.
        started = None
        try:
            with open(self.firstSyncMarker(account)) as f:
                started = self._normalized_timestamp(f.read().strip())
        except OSError:
            pass
        started = started or datetime.datetime.utcnow()
        since = started - datetime.timedelta(days=self.JOURNAL_RECENT_DAYS)
        directory = self.snapshotDirectory(account)
        complete_path = os.path.join(directory, 'complete')
        if not resumed:
            # what an earlier first sync of this account left
            for name in os.listdir(directory):
                if name in ('backfill', 'read-points', 'complete') or name.endswith(('.json', '.part')):
                    try:
                        os.unlink(os.path.join(directory, name))
                    except OSError:
                        pass
            older = os.path.join(directory, 'older')
            for name in (os.listdir(older) if os.path.isdir(older) else []):
                try:
                    os.unlink(os.path.join(older, name))
                except OSError:
                    pass
        clock = time.time()
        BlinkLogger().log_info('First sync of %s: %s the last %d days (since %s), first sync date %s'
                               % (account.id, 'resuming' if resumed else 'downloading',
                                  self.JOURNAL_RECENT_DAYS, since.isoformat(), first.isoformat()))

        pages = entries = 0
        if not os.path.exists(complete_path):
            pages, entries, downloaded = self._downloadJournal(account, directory=directory, since=since)
            if not downloaded:
                BlinkLogger().log_info('First sync of %s not complete yet (download stopped); it continues at the next sync'
                                       % account.id)
                return False
            try:
                with open(complete_path, 'w') as f:
                    f.write(datetime.datetime.utcnow().isoformat() + 'Z\n')
            except OSError as e:
                BlinkLogger().log_error('Cannot write %s: %s' % (complete_path, e))

        try:
            names = sorted(n for n in os.listdir(directory) if n.endswith('.json'))
        except OSError as e:
            BlinkLogger().log_error('Cannot list %s: %s' % (directory, e))
            return False

        # From all the pages before any is applied: no badge counts a message
        # that a later page marks read. A read since then moved them on.
        points = self._mergeReadPoints(self._snapshotReadPoints(directory), self._loadReadPoints(account))
        self._saveReadPoints(account, points)
        self.snapshot_read_points[account.id] = points
        BlinkLogger().log_info('First sync of %s: read points made for %d conversation(s) from %d page(s)'
                               % (account.id, len(points), len(names)))

        total = sum(self._journalPageCount(directory, name) for name in names)
        self._journal_apply_progress = (account, 0, total)
        self._journalProgress(account, 'apply', 0, total, force=True)
        _history_module.first_sync_accounts.add(account.id)
        self._journalBulkBegin()
        try:
            # newest first: the conversations the user is most likely to open
            complete, contacts = self._applySnapshotPages(account, directory, list(reversed(names)), points, 'recent')
        finally:
            self._journalBulkEnd()
            self._journal_apply_progress = None
            _history_module.first_sync_accounts.discard(account.id)
        # no banner: all of it is history
        self._finishJournalApply(account, contacts, {})
        if not complete:
            BlinkLogger().log_info('First sync of %s not complete yet (a page failed); it continues at the next sync'
                                   % account.id)
            return False

        # The older phase starts from here, with what this one learned.
        state = self._loadBackfillState(account) or {}
        if not state:
            state = {'since': self.journalSinceWindow(started - datetime.timedelta(days=365 * self.JOURNAL_SINCE_YEARS)),
                     'until': since.isoformat(),
                     'cursor': None, 'fetched': 0, 'downloaded': False, 'points': False, 'done': False,
                     'total': 0, 'recent': total}
        state['contacts'] = sorted(set(state.get('contacts') or []) | set(contacts))
        self._saveBackfillState(account, state)

        try:
            os.unlink(self.firstSyncMarker(account))
        except OSError:
            pass
        try:
            os.unlink(complete_path)
        except OSError:
            pass
        unread = self.snapshot_unread.pop(account.id, 0)
        BlinkLogger().log_info('First sync of %s finished in %.1fs: %d entries of the last %d days, %d unread message(s); '
                               'the older history follows in the background'
                               % (account.id, time.time() - clock, total, self.JOURNAL_RECENT_DAYS, unread))
        # The badges, once, from what is stored.
        self.reloadConversationState()
        # The Messages group has just been filled with everyone the journal
        # mentioned, so put it where the user will look.
        self.promoteMessagesGroup()
        self.announceActivation(account)
        # what the journal stored armoured is decrypted in the background
        self.notification_center.post_notification('BlinkJournalDidApply', sender=account,
                                                   data=NotificationData(first_sync=True, pages=pages, entries=entries))
        return True

    # Phase 2: the older history, in the background

    @objc.python_method
    def _backfillPath(self, account):
        return os.path.join(ApplicationData.get('journal/%s' % account.id), self.SNAPSHOT_DIRECTORY, 'backfill')

    @objc.python_method
    def _loadBackfillState(self, account):
        try:
            with open(self._backfillPath(account)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    @objc.python_method
    def _saveBackfillState(self, account, state):
        self.snapshotDirectory(account)
        path = self._backfillPath(account)
        try:
            with open(path + '.part', 'w') as f:
                json.dump(state, f)
            os.replace(path + '.part', path)
        except Exception as e:
            BlinkLogger().log_error('Cannot write %s: %s' % (path, e))

    @objc.python_method
    def snapshotBacklogPending(self, account):
        state = self._loadBackfillState(account)
        return bool(state) and not state.get('done')

    @objc.python_method
    def startSnapshotBacklog(self, account):
        """Start (or resume, after a quit or a network error) importing the
        older history of the account, unless it is done or running."""
        if account.id in self.snapshot_backlogs:
            return
        if self.quitting or not self.snapshotBacklogPending(account):
            return
        self.snapshot_backlogs.add(account.id)
        self._runSnapshotBacklog(account)

    _backlog_total = {}             # account id -> entries of the older history, when known
    _backlog_last = {}              # account id -> (phase, done, total) last posted
    _backlog_progress_posted = 0.0

    @objc.python_method
    def _backlogProgress(self, account, phase, done=None, total=None, force=False):
        """'download' or 'apply', done of total entries, then 'done'
        (BlinkJournalBacklogProgress, for the progress strip)."""
        if phase == 'done':
            self._backlog_last.pop(account.id, None)
        else:
            self._backlog_last[account.id] = (phase, done, total)
        now = time.monotonic()
        if not force and phase != 'done' and now - self._backlog_progress_posted < self.JOURNAL_PROGRESS_INTERVAL:
            return
        self._backlog_progress_posted = now
        self.notification_center.post_notification('BlinkJournalBacklogProgress', sender=account,
                                                   data=NotificationData(phase=phase, done=done, total=total,
                                                                         speed=self.journalImportSpeed()))

    @staticmethod
    def _lowerThreadPriority():
        """The older history is imported at utility QoS: the GUI goes first."""
        try:
            import ctypes
            import ctypes.util
            libc = ctypes.CDLL(ctypes.util.find_library('c'))
            QOS_CLASS_UTILITY = 0x11
            libc.pthread_set_qos_class_self_np(QOS_CLASS_UTILITY, 0)
        except Exception as e:
            BlinkLogger().log_debug('Cannot lower the priority of the journal import thread: %s' % e)

    @objc.python_method
    @run_in_thread('journal-backlog')
    def _runSnapshotBacklog(self, account):
        self._lowerThreadPriority()
        clock = time.time()
        try:
            state = self._loadBackfillState(account)
            if not state or state.get('done'):
                return
            older = self.snapshotDirectory(account, 'older')
            if not state.get('downloaded'):
                BlinkLogger().log_info('First sync of %s: downloading the older history (from %s until %s)'
                                       % (account.id, state.get('since'), state.get('until')))
                if not self._downloadSnapshotOlder(account, state, older):
                    BlinkLogger().log_info('First sync of %s: the download of the older history stopped; '
                                           'it resumes at the next sync' % account.id)
                    return
            names = sorted(n for n in os.listdir(older) if n.endswith('.json'))
            if not state.get('points'):
                points = self._mergeReadPoints(self._loadReadPoints(account), self._snapshotReadPoints(older))
                self._saveReadPoints(account, points)
                state['points'] = True
                state['total'] = sum(self._journalPageCount(older, name) for name in names)
                self._saveBackfillState(account, state)
                BlinkLogger().log_info('First sync of %s: read points made (older history) for %d conversation(s)'
                                       % (account.id, len(points)))
            else:
                points = self._loadReadPoints(account)
            self.snapshot_read_points[account.id] = points
            self._backlog_total[account.id] = sum(self._journalPageCount(older, name) for name in names)
            BlinkLogger().log_info('First sync of %s: importing %d entries of older history in %d page(s), speed %s'
                                   % (account.id, self._backlog_total[account.id], len(names), self.journalImportSpeed()))
            self._backlogProgress(account, 'apply', 0, self._backlog_total[account.id], force=True)

            def page_done(name, contacts, entries):
                if contacts:
                    state['contacts'] = sorted(set(state.get('contacts') or []) | set(contacts))
                    self._saveBackfillState(account, state)

            _history_module.first_sync_accounts.add(account.id)
            self._journalBulkBegin()
            try:
                complete, contacts = self._applySnapshotPages(account, older, list(reversed(names)), points,
                                                              'older', paced=True, page_done=page_done)
            finally:
                self._journalBulkEnd()
                _history_module.first_sync_accounts.discard(account.id)
            contacts = set(state.get('contacts') or []) | contacts
            self._finishJournalApply(account, contacts, {})
            if not complete:
                BlinkLogger().log_info('First sync of %s: a page of the older history failed; it is tried again at the next sync'
                                       % account.id)
                return

            state['done'] = True
            self._saveBackfillState(account, state)
            self.snapshot_read_points.pop(account.id, None)
            unread = self.snapshot_unread.pop(account.id, 0)
            BlinkLogger().log_info('First sync of %s: older history complete in %.1fs, %d entries, %d unread message(s)'
                                   % (account.id, time.time() - clock, state.get('total') or 0, unread))
            # The badges again: an old message nobody ever read counts.
            self.reloadConversationState()
            # The only key lookup of a first sync.
            self._lookupMissingPublicKeys(account, contacts)
            self.notification_center.post_notification('BlinkJournalDidApply', sender=account,
                                                       data=NotificationData(first_sync=True, pages=len(names),
                                                                             entries=state.get('total') or 0))
        except JournalInterrupted:
            BlinkLogger().log_info('First sync of %s: the older history import was interrupted by quitting; '
                                   'it resumes at the next start' % account.id)
        except Exception as e:
            BlinkLogger().log_error('First sync of %s: the older history import failed: %s' % (account.id, e))
            import traceback
            traceback.print_exc()
        finally:
            self._backlog_total.pop(account.id, None)
            self._backlogProgress(account, 'done')
            self.snapshot_backlogs.discard(account.id)

    @objc.python_method
    def _downloadSnapshotOlder(self, account, state, directory):
        """Page through the journal from state['since'] up to state['until'];
        network only. The position is saved per page. True when all of it is in."""
        base_url = account.sms.history_url.replace("@", "%40")
        until = self._normalized_timestamp(state.get('until'))
        for name in os.listdir(directory):
            if name.endswith('.part'):
                try:
                    os.unlink(os.path.join(directory, name))
                except OSError:
                    pass
        fetched = int(state.get('fetched') or 0)
        self._backlogProgress(account, 'download', fetched, None, force=True)
        while True:
            if self.quitting:
                raise JournalInterrupted()
            while self.journalImportSpeed() == 'paused' and not self.quitting:
                time.sleep(0.5)
            cursor = state.get('cursor')
            if cursor:
                url = "%s/%s" % (base_url, cursor)
            else:
                url = "%s?since=%s" % (base_url, state.get('since'))
            messages, status = self._fetchJournalPage(account, url)
            if status == 'auth':
                BlinkLogger().log_info('History token rejected for %s (401), requesting a new one in 30s' % account.id)
                reactor.callLater(30, self.request_token, account)
                return False
            if status != 'ok':
                return False
            if not messages:
                break
            keep = []
            reached = False
            for msg in messages:
                when = self._normalized_timestamp(msg.get('timestamp'))
                if until is not None and when is not None and when >= until:
                    reached = True      # the recent phase has the rest
                    continue
                keep.append(msg)
            if keep:
                name = self._journalFileName(keep)
                path = os.path.join(directory, name)
                try:
                    with open(path + '.part', 'w') as f:
                        json.dump({'cursor': cursor or '', 'messages': keep}, f)
                    os.replace(path + '.part', path)
                except Exception as e:
                    BlinkLogger().log_error('Cannot write journal file %s: %s' % (path, e))
                    return False
            fetched += len(keep)
            state['cursor'] = messages[-1].get('message_id') or cursor
            state['fetched'] = fetched
            self._saveBackfillState(account, state)
            self._syncLog(account)('First sync of %s: older history page downloaded (%d entries, %d so far)'
                                   % (account.id, len(keep), fetched))
            self._backlogProgress(account, 'download', fetched, None)
            if reached or not state['cursor'] or state['cursor'] == cursor:
                break
        state['downloaded'] = True
        self._saveBackfillState(account, state)
        BlinkLogger().log_info('First sync of %s: older history downloaded, %d entries' % (account.id, fetched))
        return True

    @objc.python_method
    def _lookupMissingPublicKeys(self, account, contacts):
        """Ask the server for the public key of every contact the history
        mentions that has none. The answers come as text/pgp-public-key."""
        if not pgp_messaging_possible(account):
            return
        manager = AccountManager()
        missing = []
        for uri in sorted(set(contacts or ())):
            uri = str(uri)
            if '@' not in uri or uri == str(account.id) or manager.has_account(uri):
                continue
            if os.path.exists('%s/%s.pubkey' % (self.keys_path, uri)):
                continue
            missing.append(uri)
        if not missing:
            BlinkLogger().log_info('First sync of %s: every contact has a public key' % account.id)
            return
        BlinkLogger().log_info('First sync of %s: asking the server for the public keys of %d contact(s)'
                               % (account.id, len(missing)))
        for uri in missing:
            if self.quitting:
                return
            try:
                self.sendMessage(account, 'Public key lookup', 'application/sylk-api-pgp-key-lookup', recipient=uri)
            except Exception as e:
                BlinkLogger().log_error('Cannot ask the public key of %s: %s' % (uri, e))
            time.sleep(0.2)

    # The speed of the older history import, chosen by its progress bar

    @objc.python_method
    def _loadJournalImportSpeed(self):
        if 'speed' not in self._journal_import_speed:
            parts = []
            try:
                with open(ApplicationData.get(self.JOURNAL_IMPORT_SPEED_FILE)) as f:
                    parts = f.read().split()
            except OSError:
                pass
            speed = parts[0] if parts and (parts[0] in self.JOURNAL_IMPORT_SPEEDS or parts[0] == 'paused') else 'gentle'
            resume = parts[1] if len(parts) > 1 and parts[1] in self.JOURNAL_IMPORT_SPEEDS else 'gentle'
            self._journal_import_speed['speed'] = (speed, resume)
        return self._journal_import_speed['speed']

    @objc.python_method
    def journalImportSpeed(self):
        return self._loadJournalImportSpeed()[0]

    @objc.python_method
    def setJournalImportSpeed(self, speed):
        """fast, normal, gentle; paused, and back to the speed it had."""
        current, resume = self._loadJournalImportSpeed()
        if speed == 'paused':
            if current == 'paused':
                speed = resume              # Resume
            else:
                resume = current
        elif speed in self.JOURNAL_IMPORT_SPEEDS:
            resume = speed
        else:
            return
        self._journal_import_speed['speed'] = (speed, resume)
        try:
            with open(ApplicationData.get(self.JOURNAL_IMPORT_SPEED_FILE), 'w') as f:
                f.write('%s %s\n' % (speed, resume))
        except OSError as e:
            BlinkLogger().log_error('Cannot save the journal import speed: %s' % e)
        BlinkLogger().log_info('Older history import speed: %s' % speed)
        for account_id, (phase, done, total) in list(self._backlog_last.items()):
            try:
                account = AccountManager().get_account(account_id)
            except KeyError:
                continue
            self._backlogProgress(account, phase, done, total, force=True)

    @objc.python_method
    def _waitForJournalImportSpeed(self):
        """The batch size and the pause of the current speed, waiting while paused."""
        while self.journalImportSpeed() == 'paused':
            if self.quitting:
                raise JournalInterrupted()
            time.sleep(0.5)
        return self.JOURNAL_IMPORT_SPEEDS[self.journalImportSpeed()]

    @objc.python_method
    def _journalImportPause(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.quitting:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(left, 0.5))

    @objc.python_method
    @run_in_thread('sms_sync')
    def syncConversations(self, account):
        """Bring the local history up to date with the server journal.

        Every outcome leaves a line in the log. It used to be possible for a
        sync to run, find nothing and say nothing -- indistinguishable from
        never having been called at all -- which made "did it sync?" a
        question you could only answer by reading this file.
        """
        if not account.sms.enable_replication:
            self._logSyncSkipped(account, 'replication is disabled for this account')
            return

        if not account.sms.history_token:
            self._logSyncSkipped(account, 'there is no history token yet; requesting one')
            self.requestSyncToken(account)
            return

        if not account.sms.history_url:
            self._logSyncSkipped(account, 'there is no history url yet')
            return

        try:
            self.syncConversationsInProgress[account.id]
        except KeyError:
            self.syncConversationsInProgress[account.id] = True
        else:
            # Two callers race on a fresh token: the api-token handler calls
            # this directly, and the settings change that same handler causes
            # calls it again. Expected, and not worth an info line.
            BlinkLogger().log_debug('Journal sync for %s is already running' % account.id)
            return

        if self.quitting:
            self.syncConversationsInProgress.pop(account.id, None)
            return

        self.sync_skip_logged.pop(account.id, None)
        cursor = account.sms.history_last_id
        # A first sync is one with no cursor -- nothing ever synced on this
        # device, which is what makes the journal's own message states
        # authoritative -- or one that was interrupted by quitting: the cursor
        # has moved since, but the marker says the first sync is not done.
        marker = self.firstSyncMarker(account)
        resumed = os.path.exists(marker)
        first_sync = resumed or not cursor
        if first_sync and not resumed:
            try:
                with open(marker, 'w') as f:
                    f.write(datetime.datetime.utcnow().isoformat() + 'Z\n')
            except OSError as e:
                BlinkLogger().log_error('Cannot write the first sync marker %s: %s' % (marker, e))

        # A first sync applies the journal as a snapshot, the last days first
        # (_firstSyncRecent), the older history in the background. One begun
        # by an earlier version (its pages in the journal directory, no
        # snapshot directory) is finished the way it was begun.
        legacy = resumed and not os.path.isdir(os.path.join(self.journalDirectory(account), self.SNAPSHOT_DIRECTORY))
        if first_sync and not legacy:
            done = False
            try:
                done = self._firstSyncRecent(account, resumed)
            except JournalInterrupted:
                return
            except Exception as e:
                BlinkLogger().log_error('First sync of %s failed: %s' % (account.id, e))
                import traceback
                traceback.print_exc()
            finally:
                self._journalProgress(account, 'done')
                self.syncConversationsInProgress.pop(account.id, None)
            if done:
                self.startSnapshotBacklog(account)
            return

        started = time.time()
        if resumed:
            BlinkLogger().log_info('Journal sync for %s resumes an interrupted first sync from %s (after %s)'
                                   % (account.id, account.sms.history_url, cursor or 'the start'))
        else:
            BlinkLogger().log_info('Journal sync starting for %s from %s (%s)'
                                   % (account.id, account.sms.history_url,
                                      'after %s' % cursor if cursor
                                      else 'since %s, first sync' % self.journalSinceWindow()))

        pages = entries = 0
        downloaded = applied = False
        # Released in `finally`, not per exit path: previously a non-401 HTTP
        # error returned with this flag still set, wedging journal sync for the
        # account until the app restarted.
        try:
            # On a quit during the download nothing is applied: the next start
            # downloads the rest first, then applies every page in order.
            pages, entries, downloaded = self._downloadJournal(account)
            applied = self._applyCachedJournals(account, first_sync=first_sync)
        except JournalInterrupted:
            return
        finally:
            self._journalProgress(account, 'done')
            try:
                del self.syncConversationsInProgress[account.id]
            except KeyError:
                pass

        if pages:
            # what the journal stored armoured is decrypted in the background
            self.notification_center.post_notification('BlinkJournalDidApply', sender=account,
                                                       data=NotificationData(first_sync=first_sync, pages=pages, entries=entries))
            BlinkLogger().log_info('Journal sync for %s finished in %.1fs: %d page(s), %d entries'
                                   % (account.id, time.time() - started, pages, entries))
        else:
            BlinkLogger().log_info('Journal sync for %s finished in %.1fs: the server had nothing new'
                                   % (account.id, time.time() - started))

        if not first_sync:
            # the older history of a first sync, if a quit or an error stopped it
            self.startSnapshotBacklog(account)
            return
        if not (downloaded and applied):
            BlinkLogger().log_info('First sync of %s not complete yet (%s); it continues as a first sync at the next sync'
                                   % (account.id, 'download stopped' if not downloaded else 'a page failed'))
            return

        # The first sync is done: every page downloaded and applied.
        try:
            os.unlink(marker)
        except OSError:
            pass
        BlinkLogger().log_info('First sync of %s completed' % account.id)
        # The Messages group has just been filled with everyone the journal
        # mentioned, so put it where the user will look. Done here rather than
        # where the group is created because the group usually already exists
        # by now -- it is created the first time any message is filed, which
        # on a fresh profile is during this very apply.
        self.promoteMessagesGroup()
        # The same condition sylk mobile uses for afterFirstSync (no last
        # message and no stored sync id).
        self.announceActivation(account)

    @objc.python_method
    def announceActivation(self, account):
        """Tell the account's other devices that this one has joined.

        A plain-text note to ourselves, which the journal replicates to every
        other device, matching what sylk mobile sends from afterFirstSync:
        "Account activated on <user agent>".

        Sent once per account, not once per launch. The first sync is the
        right moment because the note is an addition to a conversation the
        device has just finished reading -- announcing before the sync would
        put it above history that had not arrived yet.
        """
        if account.sms.activation_announced:
            return

        # Recorded before sending rather than after. The send is asynchronous
        # and has no success callback here, so a failure that is retried on
        # the next launch is the lesser problem: an unrecorded success would
        # announce this device again on every start.
        account.sms.activation_announced = True
        account.save()

        text = 'Account activated on %s' % SIPSimpleSettings().user_agent
        BlinkLogger().log_info('Announcing activation of %s: %s' % (account.id, text))
        self.sendMessage(account, text, 'text/plain')

    @objc.python_method
    def _logSyncSkipped(self, account, reason):
        """Say why a sync did not run -- once per reason, not once per refresh.

        syncConversations runs on every registration refresh, so logging every
        skip at info drowned the log. That is why these lines were demoted to
        debug, and why the log stopped being able to answer whether a sync had
        happened. Logging only when the reason CHANGES keeps the first
        occurrence and the recovery, and stays quiet in between.
        """
        if self.sync_skip_logged.get(account.id) == reason:
            BlinkLogger().log_debug('Journal sync skipped for %s: %s' % (account.id, reason))
            return
        self.sync_skip_logged[account.id] = reason
        BlinkLogger().log_info('Journal sync skipped for %s: %s' % (account.id, reason))


    @objc.python_method
    def _logJournalSummary(self, account, sync_summary, unhandled=None, max_contacts=50):
        """Log what a journal sync actually delivered, per contact.

        Counts every journal entry, control types included (imdn,
        imdn, pgp keys ...), because "why did this sync move
        last_message_id but show me nothing" is usually answered by seeing
        that the burst was all IMDN receipts.
        """
        if not sync_summary:
            BlinkLogger().log_info('Journal sync for %s: no entries' % account.id)
            return

        total = sum(sum(counts.values()) for counts in sync_summary.values())
        BlinkLogger().log_info('Journal sync for %s: %d entries from %d contacts'
                               % (account.id, total, len(sync_summary)))

        ordered = sorted(sync_summary.items(),
                         key=lambda item: (-sum(item[1].values()), item[0]))
        for contact, counts in ordered[:max_contacts]:
            types = ', '.join('%s=%d' % (content_type, number)
                              for content_type, number
                              in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
            BlinkLogger().log_info('  %s: %d (%s)' % (contact, sum(counts.values()), types))

        remaining = len(ordered) - max_contacts
        if remaining > 0:
            BlinkLogger().log_info('  ... and %d more contacts not listed' % remaining)

        if unhandled:
            dropped = sum(unhandled.values())
            types = ', '.join('%s=%d' % (content_type, number)
                              for content_type, number
                              in sorted(unhandled.items(), key=lambda kv: (-kv[1], kv[0])))
            BlinkLogger().log_info('  UNHANDLED: %d of %d entries dropped, no handler for: %s'
                                   % (dropped, total, types))

    @objc.python_method
    def saveContact(self, uri, data={}, create=True):
        """Store attributes (a public key, say) on the contact of uri. With
        create=False an unknown address gets no contact: the journal's old
        entries must not add to the addressbook."""
        if self.illegal_uri(uri):
            return
        if self._canonical_uri(uri) in self._bonjourConversationKeys():
            # A neighbour's public key arriving is not a reason to put them
            # in the address book. Their row lives in the Bonjour group and
            # is rebuilt from history; an entry here would be saved, synced
            # to XCAP and outlive the network it made sense on.
            BlinkLogger().log_debug('Not filing the Bonjour neighbour %s in the address book' % uri)
            return

        contact = self.getContact(uri, create=create)
        if contact is not None:
            attrs = ('public_key', 'public_key_checksum', 'name', 'organization')
            for a in attrs:
                try:
                    value = data[a]
                except KeyError:
                    pass
                else:
                    setattr(contact, a, value)
            contact.save()
        elif create:
            self._syncLog()("No contact found to save the public key for %s" % uri)
        else:
            BlinkLogger().log_debug("No contact for %s, its public key is kept in the keys folder only" % uri)

    @objc.python_method
    def illegal_uri(self, uri):
        if '@videoconference.' in uri:
            return True

        if '@guest.' in uri:
            return True

        try:
            SIPURI.parse('sip:%s' % uri)
        except:
            return True

        return False

    @objc.python_method
    def getContact(self, uri, addGroup=False, create=True):
        """The address book contact for an address, creating one if needed.

        `create=False` for callers that only want to LOOK: this method files a
        new Contact when the address is unknown, which is right for a
        conversation that is being started and wrong for anything that merely
        draws a name. A header being redrawn used to add a contact -- and a
        contact added here is saved, synced to XCAP, and comes back on the
        next launch as one more thing the address book has to reconcile.
        """
        if self.illegal_uri(uri):
            return None

        blink_contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(uri)
        if blink_contact is not None:
            contact = blink_contact.contact
        elif not create:
            return self._findContactByCanonicalURI(uri)
        else:
            # The model's groupsList only iterates contacts that are
            # already filed in a group. A contact created earlier in
            # this same burst (or from a parallel incoming message) is
            # saved to AddressbookManager but won't appear in any group
            # until addContactsToMessagesGroup() commits, which happens
            # after this lookup returns. Scan the addressbook directly
            # so that gap doesn't generate a duplicate Contact.
            contact = self._findContactByCanonicalURI(uri)
            if contact is None:
                # The last gate before an address book entry exists. Every
                # caller that can create one comes through here -- the
                # unread restore at launch, a contact-update message, a
                # public key arriving -- and each had its own idea of what
                # may be filed, so a key that is not an address got in
                # through whichever one had not been taught yet. Asked
                # once, here, where the creating actually happens.
                if not self.isFileableAddress(uri):
                    BlinkLogger().log_info('Not adding an address book contact for %s: '
                                           'not an address anybody can be written to' % uri)
                    return None
                BlinkLogger().log_info('Adding contact for %s' % uri)
                contact = NSApp.delegate().contactsWindowController.model.addContactForUri(uri)
                self.new_contacts.add(contact)

        if addGroup:
            self.addContactsToMessagesGroup()

        return contact

    @objc.python_method
    def _findContactByCanonicalURI(self, uri):
        """Return an existing Contact whose canonical URI matches `uri`,
        or None. Walks AddressbookManager.get_contacts() directly so we
        catch contacts that exist in storage but haven't been filed into
        the model's groupsList yet (the duplication race in getContact).
        Linear scan: with a few hundred contacts this is far cheaper
        than the cost of the duplicate it prevents.
        """
        canonical = self._canonical_uri(uri)
        if not canonical:
            return None
        try:
            contacts = AddressbookManager().get_contacts()
        except Exception:
            return None
        for c in contacts:
            try:
                for u in c.uris:
                    if self._canonical_uri(u.uri) == canonical:
                        return c
            except Exception:
                continue
        return None

    @objc.python_method
    def promoteMessagesGroup(self):
        """Put the Messages group at the top of the contact list."""
        try:
            NSApp.delegate().contactsWindowController.model.promoteGroupToTop('_messages')
        except Exception as e:
            BlinkLogger().log_error('Cannot promote the Messages group: %s' % e)

    @objc.python_method
    def addContactsToMessagesGroup(self):
        if len(self.new_contacts) == 0:
            return

        group_id = '_messages'
        try:
            group = next((group for group in AddressbookManager().get_groups() if group.id == group_id))
        except StopIteration:
            try:
                group = Group(id=group_id)
            except DuplicateIDError as e:
                return
            else:
                group.name = 'Messages'
                group.position = 0
                group.expanded = True
                if not self.messages_group_takes_existing and self._addressbooksAnswered():
                    self.messages_group_takes_existing = True
                    BlinkLogger().log_info('[contacts] Created the Messages group: history files the existing '
                                           'contacts of its conversations into it')
                # Position 0 is not enough on its own -- every group with an
                # unset position is also given 0, so the new group would be
                # filed among them rather than above them. Ask the model to
                # promote it when it activates; it is a one-off, so reordering
                # the list afterwards sticks.
                try:
                    NSApp.delegate().contactsWindowController.model.promoteGroupOnActivation(group_id)
                except Exception as e:
                    BlinkLogger().log_error('Cannot promote the Messages group: %s' % e)

        # Only save when membership actually changed. This runs at the end
        # of every journal sync, and an unconditional save posts a group
        # change notification that rebuilds the group in the model each time.
        #
        # A conference room is never in Messages (the rule of every client):
        # it is in Conference. Every path here -- a live message in a room's
        # chat, the history audit, the journal, a restore from Deleted -- ends
        # in this method, so it is refused here, and one filed before is
        # taken out, as Blink Qt does.
        def is_room(contact):
            try:
                return any(is_conference_uri(str(uri.uri)) for uri in contact.uris)
            except Exception:
                return False

        existing = set(group.contacts)
        added = 0
        for contact in self.new_contacts:
            if contact in existing or is_room(contact):
                continue
            group.contacts.add(contact)
            added += 1
        rooms = [contact for contact in existing if is_room(contact)]
        for contact in rooms:
            group.contacts.remove(contact)

        self.new_contacts = set()
        if added:
            BlinkLogger().log_info('Added %d contact(s) to the Messages group' % added)
        if rooms:
            BlinkLogger().log_info('Took %d conference room(s) out of the Messages group: %s'
                                   % (len(rooms), ', '.join(str(contact.name or contact.id) for contact in rooms)))
        if added or rooms:
            group.save()

    @objc.python_method
    def ensureMessagesGroupContains(self, uri):
        """Make sure `uri` has a contact and that it is filed under Messages.

        Nothing else does this any more. A contact used to reach the group
        as a side effect of opening a conversation, and journalled messages
        deliberately never open one -- so a conversation that arrived purely
        through replication had no row to appear in, no matter how many
        unread messages it carried.

        An already-known contact is filed too: being in some other group is
        no reason to be missing from the one that lists your chats.
        """
        if self.illegal_uri(uri):
            return None
        if not self.isFileableAddress(uri):
            return None
        try:
            contact = self.getContact(uri)          # creates it when absent
            if contact is None:
                return None
            self.new_contacts.add(contact)
            return contact
        except Exception as e:
            BlinkLogger().log_error('Cannot file %s under Messages: %s' % (uri, e))
            return None

    @objc.python_method
    def addMissingConversationContacts(self, uris, why):
        """Create a Messages contact for each conversation no addressbook contact
        has -- and only for those.

        The addressbook fetched from the server is the latest: what replaying old
        journal entries (or restoring unread counts at launch) finds must not
        change it. An existing contact is not refiled into Messages, and not
        brought back from Deleted or Blocked. Done at the end, once, after the
        whole journal has been applied."""
        created = 0
        filed = 0
        take_existing = self._messagesGroupTakesExisting()
        set_aside = self._setAsideContactIds() if take_existing else set()
        for uri in sorted(set(uris)):
            try:
                if self.illegal_uri(uri) or not self.isFileableAddress(uri):
                    continue
                contact = self._findContactByCanonicalURI(uri)
                if contact is None:
                    blink_contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(uri)
                    if blink_contact is not None:
                        contact = getattr(blink_contact, 'contact', None) or blink_contact
                if contact is not None:
                    # an existing contact: left where it is, unless the Messages group takes them
                    if take_existing and isinstance(contact, Contact) and contact.id not in set_aside and contact not in self.new_contacts:
                        self.new_contacts.add(contact)
                        filed += 1
                    continue
                if self.getContact(uri) is not None:      # creates it, and queues it for Messages
                    created += 1
            except Exception as e:
                BlinkLogger().log_error('Cannot add a contact for %s: %s' % (uri, e))
        if created:
            BlinkLogger().log_info('%s: added %d missing contact(s) to the Messages group' % (why, created))
        if filed:
            BlinkLogger().log_info('%s: filing %d existing contact(s) into the Messages group made or found empty this run' % (why, filed))
        self.addContactsToMessagesGroup()
        return created

    @objc.python_method
    def _addressbooksAnswered(self):
        """Whether the addressbook of every enabled account using XCAP has been fetched: only
        then does a missing or empty Messages group mean there is none on the server."""
        try:
            accounts = [account for account in AccountManager().iter_accounts()
                        if account is not BonjourAccount() and account.enabled]
        except Exception:
            return False
        return all(self.addressbookAnswered(account) for account in accounts)

    @objc.python_method
    def _messagesGroupTakesExisting(self):
        """See messages_group_takes_existing. Decided once the addressbooks are in, sticky for the run."""
        if self.messages_group_takes_existing:
            return True
        if not self._addressbooksAnswered():
            return False
        from ContactListModel import MESSAGES_GROUP_ID
        group = self._conversationGroup(MESSAGES_GROUP_ID, create=False)
        if group is None or not list(group.contacts):
            self.messages_group_takes_existing = True
            BlinkLogger().log_info('[contacts] The Messages group is %s: history files the existing contacts of its '
                                   'conversations into it' % ('missing' if group is None else 'empty'))
        return self.messages_group_takes_existing

    @objc.python_method
    def _setAsideContactIds(self):
        """Ids of the contacts in Deleted or Blocked: never filed into Messages from history."""
        from ContactListModel import DELETED_GROUP_ID
        from HistoryManager import BLOCKED_GROUP_KIND, BLOCKED_GROUP_NAME, BLOCKED_GROUP_ID, _find_group
        ids = set()
        for group in (_find_group('deleted', 'Deleted', DELETED_GROUP_ID),
                      _find_group(BLOCKED_GROUP_KIND, BLOCKED_GROUP_NAME, BLOCKED_GROUP_ID)):
            if group is not None:
                ids |= {member.id for member in group.contacts}
        return ids

    @objc.python_method
    def isFileableAddress(self, uri):
        """Whether this conversation key may become an address book contact.

        getContact CREATES one when the address is unknown, and a created
        contact is saved, synced to XCAP, and comes back on every launch --
        so the question of what may be filed has to be answered before it,
        not after.

        A Bonjour conversation is keyed by the neighbour's instance id, and
        a conversation restored from history with the neighbour away is
        addressed by a loopback placeholder. Neither is an address anybody
        can be written to, and neither belongs to a person the address book
        can hold. fileConversationContact knows this and routes a neighbour
        to the Bonjour group instead -- but it is not the only door.
        _applyRestoredUnreadCounts comes through here at launch, with the
        keys of every conversation that has unread messages and no account
        in sight, and the Bonjour group is not loaded yet at that point, so
        the shape of the key is the only thing there is to go on:

            Adding contact for 0aa407ca-4c53-46b6-ab15-f31d0b77c3ac
            Added 1 contact(s) to the Messages group

        That contact was a UUID with no address, in the user's address
        book, replicated. Deleting it -- the obvious thing to do with it --
        took the neighbour's whole conversation and its downloaded files
        with it, because deleting a contact purges the history filed under
        its addresses.
        """
        key = str(uri or '').strip()
        if not key:
            return False
        if '@' not in key and not pstn_e164(key, AccountManager().default_account):
            # An instance id, or anything else that is not an address at
            # all. Nothing to write to, so nothing to file.
            #
            # A bare phone number IS an address: that is how the addressbook
            # stores one (E.164, no domain) and how the phone writes it. This
            # test used to refuse them outright, which forced every contact the
            # messaging path created to carry a domain -- the opposite of what
            # the shared document wants.
            BlinkLogger().log_debug('Not filing %s under Messages: not an address' % key)
            return False
        if is_placeholder_uri(key):
            BlinkLogger().log_debug('Not filing %s under Messages: a placeholder address' % key)
            return False
        if self._canonical_uri(key) in self._bonjourConversationKeys():
            BlinkLogger().log_debug('Not filing %s under Messages: a Bonjour neighbour' % key)
            return False
        if is_lan_address(key):
            # a Bonjour neighbour no longer on the network, or any host on this
            # network only: the addressbook is shared by every device, anywhere
            BlinkLogger().log_debug('Not filing %s under Messages: an address on one network only' % key)
            return False
        return True

    @objc.python_method
    def _NH_BlinkFileTransferDidEnd(self, sender, data):
        """Put a file received over MSRP into the conversation.

        A file that arrives over a served account arrives as a MESSAGE --
        an application/sylk-file-transfer envelope -- and lands in the
        transcript like anything else. One that arrives over MSRP is a
        session, not a message: nothing is said, so nothing was filed, and
        the file showed up only in the File Transfers window. For a Bonjour
        neighbour that is every file they will ever send.

        So the envelope is synthesised here from what the transfer itself
        knows, and takes the same road a received message does: stored
        under the conversation, counted unread, announced, and drawn if the
        conversation happens to be open.
        """
        if getattr(sender, 'direction', None) != 'incoming':
            return                      # one of ours going out; its viewer has it
        if getattr(data, 'error', False):
            return                      # nothing arrived to file
        ft = getattr(sender, 'ft_info', None)
        account = getattr(sender, 'account', None)
        if ft is None or account is None or not ft.file_path:
            return
        try:
            self._fileIncomingTransfer(sender, ft, account)
        except Exception as e:
            BlinkLogger().log_error('Cannot put the received file %s in the conversation: %s'
                                    % (ft.file_path, e))

    @objc.python_method
    def _fileIncomingTransfer(self, sender, ft, account):
        from FileTransferCache import FileTransferCache, guess_filetype

        local_uri = str(ft.local_uri or account.id)
        # The instance id for a neighbour, resolved while they were still
        # discoverable: the link-local address on ft_info is a different one
        # every session, and a file filed under it could never be found again.
        peer = str(getattr(sender, 'remote_device_id', None) or ft.remote_uri or '')
        if not peer:
            return

        path = ft.file_path
        filename = os.path.basename(path)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = ft.file_size or 0
        meta = {
            'filename': filename,
            'filesize': size,
            'filetype': guess_filetype(path),
            'transfer_id': str(ft.transfer_id),
            'sender': {'uri': peer},
            'receiver': {'uri': local_uri},
            'direction': 'incoming',
        }
        # Where the transcript looks for a received file. The transfer wrote
        # it wherever the user receives files; this is the conversation's own
        # copy, so moving theirs does not empty the bubble, and deleting the
        # conversation takes it with it.
        FileTransferCache().store(meta, local_uri, peer, path)

        viewer = self._viewerForContact(account, peer)
        # Having the conversation open is not the same as reading it: it can
        # be a tab behind another window, or the pane can be showing someone
        # else. Unread is decided by whether the user is LOOKING, which is
        # the same rule the banner below follows and the same one a received
        # message follows.
        on_screen = self._conversationIsOnScreen(account, peer)
        timestamp = ISOTimestamp.now()
        stored = self._persistLiveMessage(
            account, peer, meta['transfer_id'], meta['transfer_id'], 'incoming',
            json.dumps(meta), FILE_TRANSFER_CONTENT_TYPE, timestamp,
            unread=not on_screen)
        BlinkLogger().log_info('Received %s (%s bytes) from %s as %s'
                               % (filename, size, peer, meta['transfer_id']))

        if viewer is not None:
            viewer.noteIncomingTransfer(meta, timestamp)
        if stored and not on_screen:
            self.fileConversationContact(peer, account)
            self.noteUnreadMessage(peer)

        # A banner unless the user is looking at this conversation, which is
        # the rule a received message follows -- having the conversation
        # open somewhere is not the same as reading it, and a file arriving
        # is the one thing about an MSRP transfer the user cannot otherwise
        # be told now that its window no longer comes to the front.
        if on_screen:
            return
        nc_body = self._notificationBody(json.dumps(meta), FILE_TRANSFER_CONTENT_TYPE)
        if nc_body is not None:
            name, icon = self.notificationIdentity(peer, None)
            NSApp.delegate().notify_new_message(name, nc_body, None, uri=peer, icon=icon)

    @objc.python_method
    @run_in_gui_thread
    def fileConversationContact(self, remote_uri, account=None):
        """File the other party under Messages because they said something.

        The membership rules used to have a hole in the middle of them.
        ensureMessagesGroupContains is reached when a journal sync brings a
        conversation in, and when a live message arrives for a conversation
        that is NOT open -- but a message handled by an open viewer went
        straight to the history table and nothing filed its contact. For
        anyone already in the group that is invisible; start a conversation
        with a contact created a moment ago and they never appear in the
        list at all, however much is said.

        On the GUI thread because the work behind it is address book and
        AppKit -- the same reason _applyRestoredUnreadCounts is.
        """
        if not remote_uri:
            return
        if account is BonjourAccount():
            # Never the address book: a UUID filed there would sync to XCAP
            # and come back on every launch, for a neighbour who is gone the
            # moment they close their laptop. The Bonjour group keeps its own
            # list instead, rebuilt from history at each activation -- but it
            # has to be told about a conversation started since then, or a
            # neighbour met and talked to and lost inside one session would
            # take their row with them.
            try:
                group = NSApp.delegate().contactsWindowController.model.bonjour_group
            except Exception as e:
                BlinkLogger().log_debug('No Bonjour group to note %s in: %s' % (remote_uri, e))
            else:
                group.note_conversation(remote_uri, ISOTimestamp.now())
            return
        try:
            self.noteMessageAccount(account, remote_uri)
            if self.ensureMessagesGroupContains(remote_uri) is not None:
                self.addContactsToMessagesGroup()
        except Exception as e:
            BlinkLogger().log_error('Cannot file %s under Messages: %s' % (remote_uri, e))

    @objc.python_method
    def mergeConversations(self, from_uri, to_uri):
        """Move one conversation's live state onto another's key.

        The stored messages are moved by the caller; these are the things
        held only in memory -- the unread badge, the place in the
        conversation order, the account last used -- which would otherwise
        keep pointing at a key nothing will mention again.
        """
        source = self._canonical_uri(from_uri)
        target = self._canonical_uri(to_uri)
        if not source or not target or source == target:
            return

        unread = self.unread_counts.pop(source, 0)
        if unread:
            self.unread_counts[target] = self.unread_counts.get(target, 0) + unread
            self._postUnreadChanged(source, 0)
            self._postUnreadChanged(target, self.unread_counts[target])

        when = self.last_message_times.pop(source, None)
        if when is not None:
            current = self.last_message_times.get(target)
            if current is None or when > current:
                self.last_message_times[target] = when
        self.message_accounts.pop(source, None)
        self.composing_states.pop(source, None)
        self.composing_deadlines.pop(source, None)

        # The conversation under the old key is not a conversation any more.
        self.closeConversationForURI(source)
        self._postConversationOrderChanged(target)

    @staticmethod
    def _sharedAccountUris():
        """active_account_uris without Bonjour: the accounts whose conversations may be
        filed in the Messages group, which XCAP shares with the other devices."""
        uris = active_account_uris()
        if uris is None:
            return None
        return [uri for uri in uris if str(uri) != str(BonjourAccount().id)]

    @objc.python_method
    def _bonjourConversationKeys(self):
        """Every instance id the Bonjour group is holding a conversation for.

        Asked rather than tested for shape: an instance id is a bare uuid,
        but so is nothing else here, and guessing from the shape of a string
        is how an address that merely looks unusual ends up treated as a
        neighbour.
        """
        try:
            group = NSApp.delegate().contactsWindowController.model.bonjour_group
        except Exception:
            return frozenset()
        keys = set(group.conversation_keys or {})
        keys.update(str(contact.id) for contact in group.contacts
                    if getattr(contact, 'id', None))
        return frozenset(self._canonical_uri(key) for key in keys)

    @objc.python_method
    def _canonical_uri(self, raw_uri):
        """Normalize a SIP URI for duplicate-detection purposes.

        Strips 'sip:'/'sips:' scheme, ';parameters', URL-encoded display
        parts and surrounding whitespace, then lower-cases the result so
        case-only variants collapse to one key. The bare result is
        intentionally left as 'user@host[:port]' — port is preserved
        because Blink stores port-suffixed URIs distinctly today, and
        we want the audit to *show* that as a duplicate rather than
        silently merge it.
        """
        if raw_uri is None:
            return ''
        s = str(raw_uri).strip()
        # strip scheme
        for scheme in ('sips:', 'sip:'):
            if s.lower().startswith(scheme):
                s = s[len(scheme):]
                break
        # strip parameters (everything after first ';')
        if ';' in s:
            s = s.split(';', 1)[0]
        # strip headers (anything after '?')
        if '?' in s:
            s = s.split('?', 1)[0]
        s = s.lower().strip()
        # A phone number is ONE party however it is spelled. The addressbook
        # stores it bare (+3180081867) and the wire delivers it as
        # +3180081867@domain; leaving those as two keys is what made them two
        # conversations, and what stopped _findContactByCanonicalURI seeing the
        # contact that already existed before it created a second one.
        # canonical_pstn_uri returns E.164 for a PSTN URI and lowercases
        # anything else, so a SIP address keeps its user@host[:port] shape.
        return canonical_pstn_uri(s, AccountManager().default_account) or s

    @objc.python_method
    def _describe_public_key(self, public_key):
        """(names_itself_as, OpenPGP key id) for a key blob, or (None, None).

        The user ids are what make a mismatch warning actionable: without
        them the log says a key looks wrong but not whose it is, which is
        the difference between spotting a misfiled key and guessing.
        """
        try:
            key, _ = pgpy.PGPKey.from_blob(public_key)
        except Exception as e:
            BlinkLogger().log_debug('Cannot parse a received public key: %s' % e)
            return None, None
        try:
            names = [self._describe_userid(uid) for uid in key.userids]
            names = [name for name in names if name] or ['(no user id)']
            key_id = str(key.fingerprint).replace(' ', '')[-16:]
        except Exception:
            return None, None
        return names, key_id

    @staticmethod
    def _describe_userid(uid):
        """'Name (comment) <email>' for a PGPUID.

        str() on a pgpy PGPUID is the object repr ('<PGPUID [UserID][date]
        at 0x...>'), which names nobody -- so the address check below never
        matched and every key was reported as misfiled.
        """
        if not getattr(uid, 'is_uid', True):
            return '(photo id)'
        name = (getattr(uid, 'name', '') or '').strip()
        comment = (getattr(uid, 'comment', '') or '').strip()
        email = (getattr(uid, 'email', '') or '').strip()
        parts = [name] if name else []
        if comment:
            parts.append('(%s)' % comment)
        if email:
            parts.append('<%s>' % email)
        return ' '.join(parts)

    @objc.python_method
    def _warn_if_key_mismatched(self, public_key, uri):
        """Flag a key about to be filed under an address it does not claim.

        A key legitimately carries an email that differs from the SIP
        address, so this warns rather than refuses -- but it is the cheapest
        signal that a key is heading for the wrong contact, and that bug
        destroys the real key silently.
        """
        names, key_id = self._describe_public_key(public_key)
        if names is None:
            self._syncLog()('Public key stored for %s (unreadable key)' % uri)
            return

        self._syncLog()(
            'Public key stored for %s: key id %s, identifies as %s'
            % (uri, key_id, ', '.join(names)))

        target = self._canonical_uri(uri)
        if not target or any(target in name.lower() for name in names):
            return
        if names == ['(no user id)']:
            # A key with no user id at all cannot name anybody; that is not
            # evidence of a misfiled key, so it does not warrant a warning.
            return
        BlinkLogger().log_warning(
            'The public key being saved for %s identifies itself as %s '
            '(key id %s). Saving anyway -- a key can legitimately name a '
            'different address, but if that is not this contact then it is '
            'the wrong key.' % (uri, ', '.join(names), key_id))

    @objc.python_method
    def _isUserRenamedContact(self, contact):
        """A contact is considered 'user-renamed' (and therefore worth
        keeping over auto-created clones) when its display name is
        present and doesn't equal any of its URIs. The auto-create path
        in addContactForUri() defaults `name = uri`, so anything where
        name != uri is a sign the user touched it.
        """
        try:
            name = (getattr(contact, 'name', '') or '').strip()
            if not name:
                return False
            lname = name.lower()
            for u in contact.uris:
                if lname == self._canonical_uri(u.uri):
                    return False
                if lname == str(u.uri).lower().strip():
                    return False
            return True
        except Exception:
            return False

    @objc.python_method
    def mergeMessagesGroupDuplicates(self):
        """Merge the contacts of the addressbook that share a canonical URI:
        an address in two contacts makes them one contact, the rule of every
        client (Blink Qt merge_duplicates, sylk-addressbook --check). Once
        only the Messages group; a call filed before the document had the
        other device's contact made the same duplicates outside it.

        Every client that merges duplicates must keep the SAME copy, or two
        of them each delete the copy the other kept and the contact is gone
        everywhere (leo_poldo@sylk.link, 2026-09-30: Blink kept the renamed
        copy, another client kept the older one). So the survivor is chosen
        from the document alone, with a rule simple enough to port verbatim:

            the lowest id (lexicographic) in the cluster.

        What made a copy worth keeping moves onto the survivor instead of
        deciding which one survives: a user-given name (from the most
        recently modified renamed copy, when the survivor's own name is only
        its address) and every address the others carry. Clusters are
        transitive -- A shares a URI with B, B with C -- so one contact is
        never both a survivor and a loser.

        Chat history is keyed by URI, not contact id, and the survivor ends
        up holding every URI of the cluster, so no timeline is orphaned.

        The survivor takes over the groups of the copies (_mergeMembership):
        not Deleted unless every copy was deleted, not Messages for a
        conference room, and Blocked is not decided here.

        Returns the number of contacts deleted.
        """
        from sipsimple.addressbook import ContactURI
        log = BlinkLogger().log_info
        groups = list(AddressbookManager().get_groups())

        def keys_of(contact):
            keys = set()
            try:
                uris = list(contact.uris)
            except Exception:
                uris = []
            for u in uris:
                try:
                    k = self._canonical_uri(u.uri)
                except Exception:
                    k = ''
                if k:
                    keys.add(k)
            return keys

        # Union-find over contact ids, joined by shared canonical URIs.
        contacts = {}
        parent = {}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        owner_of_key = {}
        live = [c for c in AddressbookManager().get_contacts() if getattr(c, '__state__', None) != 'deleted']
        for c in live:
            keys = keys_of(c)
            if not keys:
                continue    # no URIs at all -- nothing to merge by
            contacts[c.id] = c
            parent.setdefault(c.id, c.id)
            for k in keys:
                other = owner_of_key.setdefault(k, c.id)
                if other != c.id:
                    a, b = find(other), find(c.id)
                    if a != b:
                        parent[max(a, b)] = min(a, b)

        clusters = {}
        for cid in contacts:
            clusters.setdefault(find(cid), []).append(contacts[cid])

        addressbook_manager = AddressbookManager()
        deleted_total = 0
        clusters_merged = 0
        dirty = {}          # group id -> group, saved once at the end
        try:
            with addressbook_manager.transaction():
                for members in clusters.values():
                    if len(members) <= 1:
                        continue
                    survivor = min(members, key=lambda c: c.id)
                    losers = [c for c in members if c.id != survivor.id]

                    changed = []
                    if not self._isUserRenamedContact(survivor):
                        renamed = [c for c in losers if self._isUserRenamedContact(c)]
                        if renamed:
                            donor = max(renamed, key=lambda c: (str(getattr(c, 'modified_at', '') or ''), c.id))
                            changed.append('name %r -> %r (from %s)' % (survivor.name, donor.name, donor.id))
                            survivor.name = donor.name

                    have = keys_of(survivor)
                    for c in losers:
                        for u in list(c.uris):
                            k = self._canonical_uri(u.uri)
                            if k and k not in have:
                                survivor.uris.add(ContactURI(uri=u.uri, type=(u.type or '').lower() or None))
                                have.add(k)
                                changed.append('+uri %s (from %s)' % (u.uri, c.id))

                    join, leave, ask = self._mergeMembership(survivor, losers, groups)
                    changed += ['+group %s' % g.name for g in join] + ['-group %s' % g.name for g in leave]
                    for g in ask:
                        log("  -> %s in %r, %s is not: not merged, block it by hand if it should be"
                            % (','.join(c.id for c in losers if c.id in g.contacts), g.name, survivor.id))

                    log("MERGE keep id=%s name=%r drop=%s%s" % (
                        survivor.id, getattr(survivor, 'name', ''),
                        ','.join(c.id for c in losers),
                        (' -- ' + '; '.join(changed)) if changed else ''))

                    if changed:
                        try:
                            survivor.save()
                        except Exception as e:
                            log("  -> cannot save survivor id=%s, leaving the cluster alone: %s"
                                % (survivor.id, e))
                            continue

                    for g in join:
                        g.contacts.add(survivor)
                        dirty[g.id] = g
                    for g in leave:
                        g.contacts.remove(survivor)
                        dirty[g.id] = g
                    for c in losers:
                        try:
                            log("  -> delete id=%s name=%r" % (c.id, getattr(c, 'name', '')))
                            for g in groups:
                                if c.id in g.contacts:
                                    g.contacts.remove(c)
                                    dirty[g.id] = g
                            c.delete()
                            deleted_total += 1
                        except Exception as e:
                            log("  -> delete failed id=%s: %s" % (c.id, e))

                    clusters_merged += 1

                for g in dirty.values():
                    try:
                        g.save()
                    except Exception as e:
                        log("Failed to save group %s after merge: %s" % (g.id, e))
        except Exception as e:
            log("Duplicate contact merge transaction failed: %s" % e)
            return 0

        if deleted_total:
            log("Duplicate contact merge: %d cluster(s), deleted %d duplicate "
                "contact(s)" % (clusters_merged, deleted_total))
        return deleted_total

    @objc.python_method
    def _mergeMembership(self, survivor, losers, groups):
        """The groups the survivor of a merge joins, leaves, and is asked about.

        A contact folded into another is in its groups, except:
          - Deleted, unless every copy was deleted; a survivor in Deleted whose
            copies were not leaves it
          - Messages, for a conference room (no room is in Messages)
          - Blocked, unless the survivor is blocked too: asked, not decided
        Blink Qt's contact_repair.membership_plan is the same rule.
        """
        from ContactListModel import DELETED_GROUP_ID, MESSAGES_GROUP_ID
        ids = set([survivor.id] + [c.id for c in losers])
        deleted = next((g for g in groups if g.id == DELETED_GROUP_ID), None)
        all_deleted = deleted is not None and all(i in deleted.contacts for i in ids)
        try:
            room = any(is_conference_uri(str(u.uri)) for u in survivor.uris)
        except Exception:
            room = False
        try:
            blocked = _history_module._blocked_group()
        except Exception:
            blocked = None
        join, leave, ask = [], [], []
        for g in groups:
            members = set(g.contacts.ids()) if hasattr(g.contacts, 'ids') else set(c.id for c in g.contacts)
            if survivor.id in members:
                if g is deleted and not all_deleted:
                    leave.append(g)
                continue
            if not members & ids or g is deleted:
                continue
            if g.id == MESSAGES_GROUP_ID and room:
                continue
            if blocked is not None and g.id == blocked.id:
                ask.append(g)
                continue
            join.append(g)
        return join, leave, ask

    @objc.python_method
    def _NH_BlinkMessagesDidDecryptInBackground(self, sender, data):
        """Messages decrypted in the background: the text bubbles of open
        conversations show the plaintext, the previews are read again."""
        messages = data.messages or {}
        if not messages:
            return
        for viewer in list(self.allViewers()):
            chat = getattr(viewer, 'chatViewController', None)
            if chat is None:
                continue
            for msgid, entry in messages.items():
                content_type = entry.get('content_type') or ''
                if content_type not in ('text', 'text/plain', 'text/html'):
                    continue    # other kinds are drawn from the decrypted body when the page is loaded again
                try:
                    chat.updateMessage(msgid, entry['text'], content_type == 'text/html',
                                       getattr(chat, 'expandSmileys', True))
                except Exception:
                    pass
        remote_uris = sorted({entry.get('remote_uri') for entry in messages.values() if entry.get('remote_uri')})
        if remote_uris:
            self.loadMessagePreviews(remote_uris if len(remote_uris) <= 200 else None)

    @objc.python_method
    def resetDecryption(self, account):
        def done(count):
            if count:
                BlinkLogger().log_info('[pgp] %s: the private key changed, %d message(s) that could not be '
                                       'decrypted will be tried again' % (account.id, count))
                self.notification_center.post_notification('BlinkDecryptionWasReset', sender=account,
                                                           data=NotificationData(count=count))
        try:
            deferred = self.history.reset_decryption(str(account.id))
            deferred.addCallback(done)
        except Exception as e:
            BlinkLogger().log_error('Cannot reset the decryption state of %s: %s' % (account.id, e))

    @objc.python_method
    def _decrypt_pgp_for_account(self, account_id, body):
        """Decrypt a PGP-armoured body using the account's private key.

        Returns the decoded plaintext on success, ``None`` if there is
        no key or decryption fails. Reuses the per-account ``private_keys``
        cache so the key file is not re-read on every journal entry.
        """
        try:
            private_key = self.private_keys[account_id]
        except KeyError:
            private_key_path = "%s/%s.privkey" % (self.keys_path, account_id)
            try:
                private_key, _ = pgpy.PGPKey.from_file(private_key_path)
            except Exception as e:
                BlinkLogger().log_error('Cannot import PGP private key from %s: %s' % (private_key_path, str(e)))
                self.private_keys[account_id] = None
                return None
            self.private_keys[account_id] = private_key

        if not private_key:
            return None

        try:
            pgpMessage = pgpy.PGPMessage.from_blob(body.strip())
            decrypted_message = private_key.decrypt(pgpMessage)
        except (pgpy.errors.PGPDecryptionError, pgpy.errors.PGPError):
            return None

        return pgp_plaintext(decrypted_message)

    @objc.python_method
    def _decode_location_payload(self, account_id, content, metadata=None,
                                 content_type=LOCATION_CONTENT_TYPE):
        """Decode a location message into its normalised payload, or None.

        Handles all three shapes this client can meet on the wire:

          * **v2** — the cleartext lifecycle envelope arrives in
            ``metadata`` (the CPIM ``agp.Metadata`` body header live, the
            journal's metadata column on catch-up) and ``content`` is the
            armoured coordinates, or the empty string for a
            coordinate-free signal;
          * **v1** — the whole envelope is the JSON body, coordinates
            nested under ``value``;
          * the legacy ``application/sylk-message-metadata`` tick with
            ``action == 'location'``.

        Coordinates are decrypted with the account's private key when
        available; a coordinate tick we cannot decrypt returns None,
        while a signal (which has nothing to decrypt) does not.

        Memoised, because one journal entry is decoded more than once on
        its way through: _journal_message_is_notable asks whether it bumps
        the unread counter, the store path asks for the envelope to persist,
        and gotMessage asks whether it is a silent trail tick. Each of those
        was a fresh RSA decrypt of the same blob -- pure Python, holding the
        GIL -- which is why a journal page of location ticks applied at 19
        entries/s while a page of plain text managed 72000, and why the UI
        froze for the duration. The cache is small and exact (the full body
        and metadata are the key, not a hash of them), so it collapses the
        repeats within one entry without carrying anything across a page.
        """
        key = (account_id, content_type, content, repr(metadata))
        try:
            payload = self._location_payload_cache[key]
        except KeyError:
            pass
        except TypeError:
            key = None                  # unhashable body; decode without caching
        else:
            self._location_payload_cache.move_to_end(key)
            return payload

        decrypt = lambda blob: self._decrypt_pgp_for_account(account_id, blob)
        try:
            payload = location_payload(content, metadata, decrypt=decrypt,
                                       content_type=content_type)
        except Exception as e:
            BlinkLogger().log_debug('Failed to decode location payload: %s' % str(e))
            payload = None

        if key is not None:
            self._location_payload_cache[key] = payload
            while len(self._location_payload_cache) > self.LOCATION_CACHE_SIZE:
                self._location_payload_cache.popitem(last=False)
        return payload

    @objc.python_method
    def _is_silent_location_tick(self, account_id, content, metadata=None,
                                 content_type=LOCATION_CONTENT_TYPE):
        """True iff this location message must not bump the badge / raise.

        Only a coordinate **origin** (one-shot, live start, meet start,
        meet invite) opens a bubble and counts as a new message. Trail
        ticks merely move a pin that is already on screen, and the
        coordinate-free handshake / teardown signals leave a system-note
        breadcrumb rather than a chat message. If we cannot decode the
        payload at all we conservatively return False — failing to
        suppress the raise is preferable to suppressing it for a genuine
        first share.
        """
        payload = self._decode_location_payload(account_id, content, metadata, content_type)
        if payload is None:
            return False
        return not is_notable_action(payload)

    @objc.python_method
    def cachedRoutes(self, key):
        return self.route_cache.get(key)

    @objc.python_method
    def storeRoutes(self, key, routes):
        if not routes:
            return
        if key not in self.route_cache:
            BlinkLogger().log_debug('Route cached for %s' % (key,))
        self.route_cache[key] = routes

    @objc.python_method
    def invalidateRoutes(self, key, reason=''):
        if self.route_cache.pop(key, None) is not None:
            BlinkLogger().log_info('Route cache dropped for %s%s'
                                   % (key[1] if len(key) > 1 else key,
                                      (' (%s)' % reason) if reason else ''))

    @objc.python_method
    def _normalized_timestamp(self, value):
        """Naive UTC datetime for anything a message timestamp can be.

        Values reach us as ISOTimestamp, as datetime and as the string form
        SQLite hands back, some tz-aware and some not. Comparing those
        directly raises, so everything is flattened to one shape here.
        """
        if value is None:
            return None
        if isinstance(value, datetime.datetime):
            stamp = value
        else:
            text = str(value).strip().replace('T', ' ')
            if not text:
                return None
            stamp = None
            for fmt in ('%Y-%m-%d %H:%M:%S.%f%z', '%Y-%m-%d %H:%M:%S%z',
                        '%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S',
                        '%Y-%m-%d %H:%M'):
                try:
                    stamp = datetime.datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            if stamp is None:
                return None
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        return stamp

    @objc.python_method
    @run_in_green_thread
    def loadLastCallTimes(self):
        """Seed the Calls group order from history, off the GUI thread.

        Green for the same reason as loadLastMessageTimes: ChatHistory hands
        its results back through block_on, an eventlib primitive that only
        works from a green thread.

        The media types a call is stored under. 'audio' and 'video' are what
        is written now -- the column says what was negotiated -- and
        'missed-call' is the legacy spelling, kept so calls stored before
        that change still order the group.
        """
        try:
            stored = self.history.last_message_times(media_type=('audio', 'video',
                                                                 'missed-call'),
                                                     local_uri=active_account_uris())
        except Exception as e:
            BlinkLogger().log_error('Cannot read the last call times: %s' % e)
            return
        loaded = 0
        for uri, stamp in stored.items():
            key = self._canonical_uri(uri)
            when = self._normalized_timestamp(stamp)
            if not key or when is None:
                continue
            if self.last_call_times.get(key) is None or when > self.last_call_times[key]:
                self.last_call_times[key] = when
                loaded += 1
        BlinkLogger().log_info('[cdr] call order seeded from %d contact(s) with calls'
                               % loaded)
        # The Calls group was built and sorted before this map existed, so it
        # is sitting in alphabetical order right now. Ask for a reorder.
        self._postConversationOrderChanged(None)

    @objc.python_method
    @run_in_green_thread
    def loadLastMessageTimes(self):
        """Seed the conversation order from history, off the GUI thread.

        Green, not a plain worker thread: ChatHistory hands its results back
        through block_on, which is an eventlib primitive and only works from
        a green thread. Under run_in_thread it raised, the seed came back
        empty, and the Messages group quietly fell back to alphabetical.
        """
        try:
            stored = self.history.last_message_times(local_uri=active_account_uris())
        except Exception as e:
            BlinkLogger().log_error('Cannot read the last message times: %s' % e)
            return
        BlinkLogger().log_debug('History knows %d conversation(s) with messages'
                                % len(stored))
        loaded = 0
        for uri, stamp in stored.items():
            key = self._canonical_uri(uri)
            when = self._normalized_timestamp(stamp)
            if not key or when is None:
                continue
            if self.last_message_times.get(key) is None or when > self.last_message_times[key]:
                self.last_message_times[key] = when
                loaded += 1
        BlinkLogger().log_info('Conversation order seeded from %d conversation(s)' % loaded)

        # And which account each of them is being held on, for the same
        # reason: without it every conversation comes back on whatever the
        # account popup says after a restart, rather than on the account
        # it was actually being held on.
        try:
            accounts = self.history.last_message_accounts(local_uri=active_account_uris())
        except Exception as e:
            BlinkLogger().log_error('Cannot read the last message accounts: %s' % e)
            accounts = {}
        for uri, local_uri in accounts.items():
            key = self._canonical_uri(uri)
            if key and local_uri and key not in self.message_accounts:
                self.message_accounts[key] = str(local_uri)
        if accounts:
            BlinkLogger().log_info('Conversation accounts seeded from %d conversation(s)'
                                   % len(accounts))
        if loaded:
            self._postConversationOrderChanged(None)

        # `stored` is every conversation the history holds, which is the only
        # complete answer to who belongs in the Messages group -- so the audit
        # rides on the read that already has it rather than making its own.
        # Except Bonjour's: the group is shared with the other devices, a
        # neighbour's conversation stays on this one, and a row filed under an
        # address the neighbour answered on would otherwise become a contact.
        shared = self._sharedAccountUris()
        if shared is not None and shared != active_account_uris():
            try:
                stored = self.history.last_message_times(local_uri=shared)
            except Exception as e:
                BlinkLogger().log_error('Cannot read the last message times: %s' % e)
                stored = {}
        self.auditMessagesGroupAgainstHistory(stored)

        self.loadMessagePreviews()

    @objc.python_method
    @run_in_gui_thread
    def auditMessagesGroupAgainstHistory(self, stored):
        """Make the Messages group match what the history actually holds.

        Membership is maintained by EVENTS -- a message arrives, a journal
        sync lands, a conversation is opened -- and every one of those can be
        missed after the fact. A contact removed from the group by hand is
        never put back; a group deleted on another device takes all of them
        at once and the reload leaves the members behind; a contact created
        before the group existed was filed by whichever path made it.

        The one audit that did run at launch is inside
        _applyRestoredUnreadCounts, and it walks the conversations with
        UNREAD messages. A conversation that has been read is invisible to
        it -- permanently, because nothing will ever make it unread again.
        That is the hole this closes: mi@sylk.link had a contact, in four
        other groups, with a read conversation behind it, and no row under
        Messages.

        The history is the record of who has been talked to, so anything in
        it belongs in the group; contacts are created when absent, exactly as
        the live path does. Removed conversations are NOT resurrected --
        last_message_times filters the tombstoned rows out in SQL, and the
        in-memory removal set is checked again here in case that seed has not
        landed yet.

        On the GUI thread because address book and AppKit work has to be, for
        the same reason _applyRestoredUnreadCounts is.
        """
        if not stored:
            return

        # Canonical key -> the address as history spells it. The key
        # de-duplicates (two spellings of one address are one conversation);
        # the raw uri is what a created contact has to carry.
        wanted = {}
        for uri in stored:
            key = self._canonical_uri(uri)
            if not key or key in wanted:
                continue
            if key in self.deleted_conversations:
                continue
            if not self.isFileableAddress(uri):
                continue
            wanted[key] = uri
        if not wanted:
            return

        from ContactListModel import MESSAGES_GROUP_ID
        group = self._conversationGroup(MESSAGES_GROUP_ID, create=False)
        present = set()
        if group is not None:
            for contact in group.contacts:
                try:
                    for u in contact.uris:
                        key = self._canonical_uri(u.uri)
                        if key:
                            present.add(key)
                except Exception:
                    continue

        missing = [uri for key, uri in wanted.items() if key not in present]
        if not missing:
            BlinkLogger().log_debug('Messages group audit: all %d conversation(s) filed'
                                    % len(wanted))
            return

        BlinkLogger().log_info('Messages group audit: %d of %d conversation(s) in the '
                               'history are not filed under Messages'
                               % (len(missing), len(wanted)))
        filed = 0
        for uri in missing:
            if self.ensureMessagesGroupContains(uri) is not None:
                filed += 1
            else:
                BlinkLogger().log_debug('Messages group audit: cannot file %s' % uri)
        if filed:
            self.addContactsToMessagesGroup()

    @objc.python_method
    @run_in_green_thread
    def loadUnreadCounts(self):
        """Restore the unread badges from the table.

        Green, like loadLastMessageTimes and for the same reason: the
        history answers through block_on, which quietly returns nothing
        when it is called from anywhere else.
        """
        try:
            stored = self.history.unread_counts(local_uri=active_account_uris())
        except Exception as e:
            BlinkLogger().log_error('Cannot read the unread counts: %s' % e)
            return

        counts = {}
        for uri, count in stored.items():
            key = self._canonical_uri(uri)
            if key and count > 0:
                counts[key] = counts.get(key, 0) + count
        if not counts:
            BlinkLogger().log_debug('No unread messages were waiting')
            return
        # only conversations of accounts the addressbook is shared by may get a
        # contact; a Bonjour neighbour's stay out of the Messages group
        fileable = None
        shared = self._sharedAccountUris()
        if shared is not None and shared != active_account_uris():
            try:
                fileable = {self._canonical_uri(uri) for uri, count in
                            self.history.unread_counts(local_uri=shared).items() if count > 0}
            except Exception as e:
                BlinkLogger().log_error('Cannot read the unread counts: %s' % e)
                fileable = set()
        self._applyRestoredUnreadCounts(counts, fileable)

    @objc.python_method
    @run_in_gui_thread
    def reloadConversationState(self):
        """Rebuild the badges and the conversation order from history.

        The seeds it calls only ever merge upward -- loadLastMessageTimes
        keeps the later timestamp, _applyRestoredUnreadCounts ADDS to the
        counts and announces only the keys it restored. That is right at
        startup, where they are filling in from nothing, and wrong here,
        where the whole point is that some conversations must now count for
        less or for nothing at all. So the dictionaries are emptied first,
        and the keys that had a badge before are announced as zero: the
        contact list is told what to take away, since nothing in the
        re-seed will mention them again.

        Messages-group membership is deliberately left alone. It is
        address-book state the user can see and edit, and a contact whose
        only traffic was on a switched-off account is better left in the
        list without a badge than removed from the user's address book by a
        settings toggle -- re-enabling the account brings the badge back.
        """
        had_unread = [key for key, count in self.unread_counts.items() if count]
        self.unread_counts.clear()
        self.last_message_times.clear()
        self.last_call_times.clear()
        self.message_accounts.clear()
        self.message_previews.clear()

        for key in had_unread:
            self._postUnreadChanged(key, 0)
        self._postConversationOrderChanged(None)

        self.loadLastMessageTimes()
        self.loadLastCallTimes()
        self.loadUnreadCounts()

    @objc.python_method
    @run_in_gui_thread
    def _applyRestoredUnreadCounts(self, counts, fileable=None):
        """Put the restored badges on screen, on the GUI thread.

        The counting happens in a green thread because that is the only
        place the history will answer, but filing contacts into the
        Messages group is address-book and AppKit work. Doing that from
        the green thread was corrupting objects the run loop later
        released, which surfaced as a crash inside a timer with nothing to
        do with any of this.
        """
        restored = 0
        for key, count in counts.items():
            self.unread_counts[key] = self.unread_counts.get(key, 0) + count
            restored += count

        BlinkLogger().log_info('Restored %d unread message(s) in %d conversation(s)'
                               % (restored, len(counts)))
        keys = [key for key in counts if fileable is None or key in fileable]
        self.addMissingConversationContacts(keys, 'Unread conversations at start')
        for key, count in counts.items():
            self._postUnreadChanged(key, self.unread_counts.get(key, count))

    @objc.python_method
    def noteMessageTime(self, remote_uri, timestamp):
        """Record when a conversation last carried a message."""
        key = self._canonical_uri(remote_uri)
        when = self._normalized_timestamp(timestamp)
        if not key or when is None:
            return
        # Before the early return below, not after: a message that is older
        # than the newest one we already know about is still news to a
        # conversation that has been removed, and the revival rule is about
        # the removal's clock rather than the conversation's.
        self._reviveDeletedConversation(key, when)
        # Whatever the time says: a message older than the newest one can
        # still be the newest TEXT, and the refresh re-reads rather than
        # guesses.
        self.refreshMessagePreview(remote_uri)
        known = self.last_message_times.get(key)
        if known is not None and when <= known:
            return
        self.last_message_times[key] = when
        self._postConversationOrderChanged(key)

    @objc.python_method
    def refreshMessagePreview(self, remote_uri):
        """Re-read one conversation's preview after its messages changed."""
        if not remote_uri:
            return
        if self._inJournalBulk():
            self._previews_stale_during_bulk.add(str(remote_uri))
            return
        self.loadMessagePreviews([str(remote_uri)])

    @objc.python_method
    def loadMessagePreviews(self, remote_uris=None):
        """Read the preview candidates for some conversations, or all of them.

        Callable from any thread: the query is a Deferred on the database
        thread, the decryption runs on a worker of its own, and the result
        lands on the GUI thread.
        """
        try:
            d = self.history.last_text_messages_async(local_uri=active_account_uris(),
                                                      remote_uri=remote_uris)
        except Exception as e:
            BlinkLogger().log_error('Cannot read the message previews: %s' % e)
            return
        try:
            d.addCallback(lambda result: self._buildMessagePreviews(result, remote_uris))
            d.addErrback(lambda failure: BlinkLogger().log_error(
                'Cannot read the message previews: %s' % failure.getErrorMessage()))
        except AttributeError:
            pass

    @objc.python_method
    @run_in_thread('message_previews')
    def _buildMessagePreviews(self, result, remote_uris):
        """Pick each conversation's preview from its candidates.

        Off the GUI thread because a candidate may be armoured: a message
        stored while its conversation was closed keeps its ciphertext until
        somebody opens it. It is decrypted here and the plaintext written
        back, exactly as opening the conversation would, so the cost is
        paid once rather than on every launch.
        """
        from MessageHost import conversation_preview, is_pgp_armoured
        try:
            rows, reaction_ids = result
        except Exception:
            return
        best = {}
        settled = set()
        decrypted = 0
        for row in rows:
            remote = row['remote_uri']
            if remote in settled:
                continue
            body = row['body']
            if isinstance(body, bytes):
                try:
                    body = body.decode('utf-8')
                except UnicodeDecodeError:
                    continue
            if is_pgp_armoured(body):
                if row.get('decrypted') == '2':
                    continue        # failed before, tried again when the key changes
                plain = self._decrypt_pgp_for_account(row['local_uri'], body)
                if plain is None:
                    if self.private_keys.get(row['local_uri']):
                        # a key we hold that does not open it: remembered
                        self.history.store_undecryptable_message(row['msgid'], 'no private key on this device opens it')
                    continue
                body = plain
                decrypted += 1
                try:
                    self.history.update_decrypted_message(row['msgid'], plain)
                except Exception as e:
                    BlinkLogger().log_error('Failed to persist decrypted message %s: %s'
                                            % (row['msgid'], e))
            text = conversation_preview(body, row['content_type'], row['msgid'], reaction_ids)
            if text is None:
                continue
            settled.add(remote)
            key = self._canonical_uri(remote)
            when = self._normalized_timestamp(row['time'])
            if not key or when is None:
                continue
            # Two spellings of one address are one conversation: the newer wins.
            if key not in best or when > best[key][0]:
                best[key] = (when, text)
        if decrypted:
            BlinkLogger().log_debug('Decrypted %d message(s) for the conversation previews'
                                    % decrypted)
        self._applyMessagePreviews(best, remote_uris)

    @objc.python_method
    @run_in_gui_thread
    def _applyMessagePreviews(self, best, remote_uris):
        if remote_uris is None:
            asked = set(self.message_previews) | set(best)
        else:
            asked = set(filter(None, (self._canonical_uri(uri) for uri in remote_uris))) | set(best)
        changed = []
        for key in asked:
            value = best.get(key)
            if self.message_previews.get(key) == value:
                continue
            if value is None:
                self.message_previews.pop(key, None)
            else:
                self.message_previews[key] = value
            changed.append(key)
        if not changed:
            return
        if remote_uris is None:
            BlinkLogger().log_info('Conversation previews loaded for %d conversation(s)'
                                   % len(self.message_previews))
        self.notification_center.post_notification(
            'BlinkConversationPreviewChanged', sender=self,
            data=NotificationData(keys=None if remote_uris is None else changed))

    @objc.python_method
    def lastMessagePreviewForURI(self, remote_uri):
        """(naive UTC datetime, text) for the conversation, or None."""
        return self.message_previews.get(self._canonical_uri(remote_uri))

    @objc.python_method
    def lastMessageTimeForURI(self, remote_uri):
        return self.last_message_times.get(self._canonical_uri(remote_uri))

    @objc.python_method
    def lastCallTimeForURI(self, remote_uri):
        return self.last_call_times.get(self._canonical_uri(remote_uri))

    @objc.python_method
    def noteCallTime(self, remote_uri, when):
        """Record a call that just happened, so the Calls group reorders
        without waiting for a restart. Merges upward only."""
        key = self._canonical_uri(remote_uri)
        when = self._normalized_timestamp(when)
        if not key or when is None:
            return
        known = self.last_call_times.get(key)
        if known is None or when > known:
            self.last_call_times[key] = when

    @objc.python_method
    def _postConversationOrderChanged(self, key):
        # A journal apply walks thousands of messages; announcing each one
        # would re-sort and redraw the contact list thousands of times. The
        # burst collapses into a single notification when the apply ends.
        if self._inJournalBulk():
            self._order_changed_during_bulk = True
            return
        self.notification_center.post_notification(
            'BlinkConversationOrderChanged', sender=self,
            data=NotificationData(key=key))

    @objc.python_method
    def fileTransferBaseURL(self, account):
        """Where this account uploads files, or None if we cannot tell.

        Three sources, in order of how much they can be trusted: what a
        received transfer told us (the server's own URL, stored on the
        account the first time one arrives), what the journal URL implies,
        and nothing. Deriving from the journal URL is a guess about one
        path segment, so the guess is logged -- but only when the answer
        changes, since this is called per transfer and per composer and was
        repeating the same line four times in a row.
        """
        try:
            stored = account.sms.file_transfer_url
        except AttributeError:
            stored = None
        if stored:
            return str(stored)

        try:
            history_url = str(account.sms.history_url or '')
        except AttributeError:
            history_url = ''
        if not history_url:
            return None

        root = history_url.split('/messages')[0].rstrip('/')
        if root == history_url.rstrip('/'):
            # No /messages to cut: the journal URL is shaped in a way this
            # derivation does not know, and inventing a path from it would
            # be worse than saying so.
            self._logDerivedTransferURL(account, None,
                                        'Cannot derive the file transfer URL from %s; it will be '
                                        'learned from the first file received' % history_url)
            return None
        derived = root + FILE_TRANSFER_PATH
        self._logDerivedTransferURL(account, derived,
                                    'File transfer URL derived from the journal URL: %s' % derived)
        return derived

    @objc.python_method
    def _logDerivedTransferURL(self, account, derived, message):
        """Log a derived transfer URL once, not on every derivation."""
        if self.transfer_url_logged.get(account.id, False) == derived:
            return
        self.transfer_url_logged[account.id] = derived
        BlinkLogger().log_info(message)

    @objc.python_method
    def noteFileTransferURL(self, account, body):
        """Learn the endpoint from a transfer that has just arrived.

        Cheap enough to call on every file-transfer message: it returns at
        the first sight of a stored value, which is the second message
        onwards.
        """
        try:
            if account.sms.file_transfer_url:
                return
        except AttributeError:
            return

        meta = file_transfer_envelope(body)
        if not meta:
            return
        base = base_url_from_transfer(meta.get('url'))
        if not base:
            return
        try:
            account.sms.file_transfer_url = base
            account.save()
            BlinkLogger().log_info('File transfer URL for %s learned from an incoming '
                                   'transfer: %s' % (account.id, base))
        except Exception as e:
            BlinkLogger().log_error('Cannot remember the file transfer URL: %s' % e)

    # -- removed conversations ----------------------------------------------
    #
    # Removed is not deleted. A conversation-remove arriving over the wire
    # marks every row of the conversation as a tombstone and files its
    # contact under Deleted: nothing is taken off the disc, so the history
    # and the files downloaded from it are still there to be restored. The
    # user emptying the Deleted group is what finally deletes them, and it
    # goes through purgeConversationsForURIs below.
    #
    # canonical uri -> epoch seconds at which the conversation was removed.
    # Held in memory because it is asked on the arrival of every message:
    # activity NEWER than that moment brings the conversation back, and an
    # old journal entry replayed afterwards must not.
    deleted_conversations = {}

    @objc.python_method
    @run_in_green_thread
    def loadDeletedConversations(self):
        """Seed the removed set from history, off the GUI thread.

        Green for the same reason as loadLastMessageTimes: ChatHistory
        answers through block_on. Derived from the rows themselves rather
        than from the Deleted group, so the two cannot drift -- the rows
        are what every read filters on.
        """
        try:
            stored = self.history.deleted_conversations()
        except Exception as e:
            BlinkLogger().log_error('Cannot read the deleted conversations: %s' % e)
            return
        for uri, (rows, when) in stored.items():
            key = self._canonical_uri(uri)
            if key:
                self.deleted_conversations[key] = when
        if stored:
            BlinkLogger().log_info('%d removed conversation(s) are waiting in Deleted'
                                   % len(stored))

    @objc.python_method
    def applyConversationRemoval(self, account, payload, before_time=None):
        """A conversation was removed on another device.

        Marks it and takes it off the screen; the address book is left alone.
        The device that removed it moved the contact to Deleted on the
        server itself, and that reaches every device through XCAP: filing it
        again here re-deleted a contact restored since, whenever an old
        removal arrived late (missed while offline, delivered at register).
        `before_time` is when the removal was performed: rows newer
        than that are left alone, so a notice replayed out of the journal
        cannot hide a conversation that has since come back to life.

        `payload` is whatever the notice carried -- the address on its own,
        or {"contact": ...}, live as bytes or replayed as text. Both shapes
        are in the wild, exactly as for conversation-read.
        """
        remote_uri = self._removalContact(payload)
        if not remote_uri:
            BlinkLogger().log_error('Cannot read the conversation removal %r' % payload)
            return
        key = self._canonical_uri(remote_uri)
        if not key or self.illegal_uri(remote_uri):
            return
        if self._isEchoOfOwnConversationRemove(key):
            BlinkLogger().log_debug('Own conversation removal for %s echoed back, ignored' % key)
            return
        when = int(time.time())
        try:
            self.history.tombstone_conversation(str(account.id), remote_uri,
                                                before_time=before_time, when=when)
        except Exception as e:
            BlinkLogger().log_error('Cannot mark the conversation with %s deleted: %s'
                                    % (remote_uri, e))
            return

        self.deleted_conversations[key] = when
        self.closeConversationForURI(key)
        self.last_message_times.pop(key, None)
        self.message_previews.pop(key, None)
        if self.unread_counts.pop(key, None):
            self._postUnreadChanged(key, 0)
        self._postConversationOrderChanged(key)
        # live or from the journal: the addressbook from the server says where its contact lives
        self._syncLog(account)('Conversation with %s removed%s (contact left where the addressbook has it)'
                               % (remote_uri, ' from the journal' if self._inJournalBulk() else ''))

    @objc.python_method
    def _removalContact(self, content):
        """The address a conversation removal is about, or None."""
        if content is None:
            return None
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'replace')
        return self._conversationReadContact(str(content))

    @objc.python_method
    def _reviveDeletedConversation(self, key, when):
        """Bring a removed conversation back when something new arrives.

        NEW is the whole of it: only activity later than the moment of the
        removal counts. A message replayed from the journal, or a delivery
        echo of something that was already there when the conversation was
        removed, is not the conversation coming back to life -- and if an
        old message could revive it, no removal would ever survive the next
        sync. Same rule as Sylk Mobile's _reviveDeletedContactForActivity.
        """
        removed_at = self.deleted_conversations.get(key)
        if removed_at is None:
            return False
        if self._inJournalBulk():
            # journal entries do not change the addressbook: a contact the
            # server's addressbook has in Deleted stays there
            return False
        try:
            stamp = int(when.replace(tzinfo=datetime.timezone.utc).timestamp())
        except Exception:
            return False
        if stamp <= removed_at:
            return False
        self._syncLog()('Conversation with %s came back: a message from %s is '
                               'newer than the removal' % (key, when))
        # A contact deleted here comes back whole -- every address of it --
        # like Sylk Mobile's _reviveDeletedContactForActivity.
        contact = self._findContactByCanonicalURI(key)
        if contact is not None and self._isInDeletedGroup(contact):
            self._reviveDeletedContact(contact)
        else:
            self.restoreConversation(key)
        return True

    @objc.python_method
    def _isInDeletedGroup(self, contact):
        from ContactListModel import DELETED_GROUP_ID
        group = self._conversationGroup(DELETED_GROUP_ID, create=False)
        try:
            return group is not None and contact in set(group.contacts)
        except Exception:
            return False

    @objc.python_method
    @run_in_gui_thread
    def _reviveDeletedContact(self, contact):
        with AddressbookManager().transaction():
            self.restoreDeletedContacts([contact])
        NotificationCenter().post_notification("BlinkContactsHaveChanged", sender=None)   # None: a full reload

    @objc.python_method
    def restoreConversation(self, remote_uri):
        """Un-hide a removed conversation and file it back under Messages."""
        key = self._canonical_uri(remote_uri)
        if not key:
            return
        self.deleted_conversations.pop(key, None)
        try:
            deferred = self.history.restore_conversation(self.message_accounts.get(key),
                                                         remote_uri)
        except Exception as e:
            BlinkLogger().log_error('Cannot restore the conversation with %s: %s'
                                    % (remote_uri, e))
            return
        self.fileConversationAsDeleted(remote_uri, False)
        # The seeds below READ the rows this restore is un-hiding, so they
        # wait for it: fired straight away they race the update in the
        # database thread pool and the conversation comes back with no time
        # against it and no unread badge until the next restart.
        try:
            deferred.addCallback(lambda result: self._conversationRestored(key))
        except AttributeError:
            self._conversationRestored(key)

    @objc.python_method
    def _conversationRestored(self, key):
        """Rebuild what the hidden rows were keeping out of the maps."""
        self._postConversationOrderChanged(key)
        # The restored rows carry their own times and unread marks; the
        # in-memory maps are rebuilt from them rather than guessed at here.
        self.loadLastMessageTimes()
        self.loadLastCallTimes()
        self.loadUnreadCounts()

    @objc.python_method
    @run_in_gui_thread
    def fileConversationAsDeleted(self, uri, deleted):
        """Move a conversation's contact between Messages and Deleted.

        Address-book work, so it happens on the GUI thread: the removal
        itself can arrive on any of them.
        """
        contact = self._findContactByCanonicalURI(uri)
        if contact is None:
            return
        self.fileContactAsDeleted(contact, deleted, label=uri)

    @objc.python_method
    def fileContactAsDeleted(self, contact, deleted, label=None, to_messages=True):
        """Move one address book contact into Deleted, or out of it.

        GUI thread only. A contact in Deleted is in no other group: deleting
        takes it out of every one (Messages, Calls, Tel, Conference and the
        user's own), as Sylk Mobile and Blink Qt do. A restore files it back
        into Tel and Conference by its addresses, and into Messages when it
        has a conversation.
        """
        uri = label or getattr(contact, 'name', '') or contact.id
        # Imported here rather than at module scope: ContactListModel
        # reaches back into this module, and the pair of top-level imports
        # is a cycle.
        from ContactListModel import DELETED_GROUP_ID, MESSAGES_GROUP_ID
        try:
            if deleted:
                target = self._conversationGroup(DELETED_GROUP_ID, create=True)
                if target is not None and contact not in set(target.contacts):
                    target.contacts.add(contact)
                    target.save()
                left = []
                for group in AddressbookManager().get_groups():
                    if group.id == DELETED_GROUP_ID:
                        continue
                    try:
                        if contact in set(group.contacts):
                            group.contacts.remove(contact)
                            group.save()
                            left.append(group.name or group.id)
                    except Exception as e:
                        BlinkLogger().log_error('Cannot take %s out of %s: %s' % (uri, group.name or group.id, e))
                if left:
                    BlinkLogger().log_info('[trash] %s taken out of %s' % (uri, ', '.join(left)))
                self._setPresenceSubscription(contact, False, uri)
            else:
                source = self._conversationGroup(DELETED_GROUP_ID, create=False)
                if source is not None and contact in set(source.contacts):
                    source.contacts.remove(contact)
                    source.save()
                self._setPresenceSubscription(contact, True, uri)
                # back into Tel and Conference by its addresses (as if they had just been added)
                _history_module.refile_contact_by_addresses(contact, [])
                # Back into Messages through the one place that knows how to
                # make that group -- including promoting it to the top, which
                # a plain create does not do.
                if to_messages:
                    self.new_contacts.add(contact)
                    self.addContactsToMessagesGroup()
        except Exception as e:
            BlinkLogger().log_error('Cannot file %s as %s: %s'
                                    % (uri, 'deleted' if deleted else 'restored', e))

    @objc.python_method
    def _setPresenceSubscription(self, contact, subscribe, label=None):
        """No presence subscription for a contact in Deleted; a restore subscribes again,
        unless its presence is blocked. The flag is in the addressbook, so every device of
        the account follows."""
        try:
            if bool(contact.presence.subscribe) == subscribe:
                return
            if subscribe and contact.presence.policy == 'block':
                return
            contact.presence.subscribe = subscribe
            contact.save()
        except Exception as e:
            BlinkLogger().log_error('Cannot %s presence of %s: %s'
                                    % ('subscribe to' if subscribe else 'unsubscribe from', label or contact.id, e))
            return
        BlinkLogger().log_info('[trash] Presence of %s %s'
                               % (label or getattr(contact, 'name', '') or contact.id,
                                  'subscribed again' if subscribe else 'no longer subscribed'))

    @objc.python_method
    def unsubscribeDeletedContacts(self):
        """Stop the presence subscription of every contact already in Deleted."""
        from ContactListModel import DELETED_GROUP_ID
        group = self._conversationGroup(DELETED_GROUP_ID, create=False)
        if group is None:
            return
        contacts = [contact for contact in group.contacts if contact.presence.subscribe]
        if not contacts:
            return
        with AddressbookManager().transaction():
            for contact in contacts:
                self._setPresenceSubscription(contact, False)

    # -- deleted contacts (Sylk Mobile's two-stage delete) --------------------
    #
    # Stage 1, Delete: the contact moves to the Deleted group and every
    # message exchanged with any of its addresses is tombstoned. Nothing
    # leaves the disc and nothing is said to the server or the other
    # devices: it is one Restore away from being exactly as it was.
    #
    # Stage 2, Delete Permanently (from inside Deleted): the messages and
    # files go, the contact is deleted from XCAP, and a conversation-remove
    # tells the other devices to drop the thread too.

    ownConversationRemovals = {}
    OWN_CONVERSATION_REMOVE_TTL = 60

    @objc.python_method
    def _contactURIKeys(self, contact):
        keys = []
        try:
            for u in contact.uris:
                key = self._canonical_uri(u.uri)
                if key and key not in keys and not self.illegal_uri(key):
                    keys.append(key)
        except Exception:
            pass
        return keys

    @objc.python_method
    def softDeleteContacts(self, contacts, spared=()):
        """Stage 1: move address book contacts to Deleted, hide their messages.

        `spared`: conversation keys that stay visible, addresses another contact
        lists too whose messages the user chose to keep for that contact."""
        when = int(time.time())
        bonjour = self._bonjourConversationKeys()
        spared = set(spared)
        for contact in contacts:
            kept = [key for key in self._contactURIKeys(contact) if key in spared]
            if kept:
                BlinkLogger().log_info('[trash] Keeping the conversation with %s: another contact lists it' % ', '.join(kept))
            for key in self._contactURIKeys(contact):
                if key in bonjour or key in spared:
                    continue
                try:
                    self.history.tombstone_conversation(None, key, when=when)
                except Exception as e:
                    BlinkLogger().log_error('Cannot mark the conversation with %s deleted: %s'
                                            % (key, e))
                    continue
                # Armed even when there is no message yet: activity newer than
                # this moment is what brings the contact back, same rule as a
                # removal that came over the wire.
                self.deleted_conversations[key] = when
                self.closeConversationForURI(key)
                self.last_message_times.pop(key, None)
                self.message_previews.pop(key, None)
                if self.unread_counts.pop(key, None):
                    self._postUnreadChanged(key, 0)
                self._postConversationOrderChanged(key)
            self.fileContactAsDeleted(contact, True)
            BlinkLogger().log_info('[trash] Contact %s moved to Deleted' % (contact.name or contact.id))

    @objc.python_method
    def restoreDeletedContacts(self, contacts):
        """Un-trash: messages come back and the contact leaves Deleted.

        Back into Messages only if there turned out to be messages to
        restore -- a contact that never had a conversation was never in
        Messages, and a restore puts things back as they were.
        """
        for contact in contacts:
            keys = self._contactURIKeys(contact)
            deferreds = []
            for key in keys:
                self.deleted_conversations.pop(key, None)
                try:
                    deferreds.append(self.history.restore_conversation(None, key))
                except Exception as e:
                    BlinkLogger().log_error('Cannot restore the conversation with %s: %s'
                                            % (key, e))
            self.fileContactAsDeleted(contact, False, to_messages=False)
            BlinkLogger().log_info('[trash] Contact %s restored from Deleted' % (contact.name or contact.id))
            self._afterContactRestore(contact, keys, deferreds)

    @objc.python_method
    def _afterContactRestore(self, contact, keys, deferreds):
        counts = []

        def collect(result):
            try:
                counts.append(int(result or 0))
            except (TypeError, ValueError):
                pass
            return result

        def finished(result=None):
            if sum(counts) > 0:
                self._addRestoredContactToMessages(contact)
            for key in keys:
                self._conversationRestored(key)

        live = [d for d in deferreds if hasattr(d, 'addCallback')]
        for d in live:
            d.addCallback(collect)
        if live:
            # The db thread runs its queue in order: the last one done means all are.
            live[-1].addBoth(finished)
        else:
            finished()

    @objc.python_method
    @run_in_gui_thread
    def _addRestoredContactToMessages(self, contact):
        self.new_contacts.add(contact)
        self.addContactsToMessagesGroup()

    @objc.python_method
    def noteOwnConversationRemove(self, contact):
        key = self._canonical_uri(contact)
        if key:
            self.ownConversationRemovals.setdefault(key, []).append(time.monotonic())

    @objc.python_method
    def _isEchoOfOwnConversationRemove(self, key):
        pending = self.ownConversationRemovals.get(key, []) if key else []
        horizon = time.monotonic() - self.OWN_CONVERSATION_REMOVE_TTL
        pending = [t for t in pending if t >= horizon]
        echo = bool(pending)
        if echo:
            pending.pop(0)
        if pending:
            self.ownConversationRemovals[key] = pending
        else:
            self.ownConversationRemovals.pop(key, None)
        return echo

    @objc.python_method
    def announceConversationRemoval(self, uris, include_own=False):
        """Stage 2 on the wire: tell our other devices, via SylkServer.

        Same request Sylk Mobile makes with account.removeConversation,
        carried as application/sylk-api-conversation-remove from each of
        our accounts to itself. The server journals it and relays
        application/sylk-conversation-remove to every device, this one
        included -- that echo is swallowed.
        """
        keys = [self._canonical_uri(u) for u in uris]
        keys = [k for k in keys if k]
        if not keys:
            return
        accounts = [a for a in AccountManager().get_accounts()
                    if a is not BonjourAccount() and a.enabled
                    and getattr(a.sms, 'enable_replication', False)]
        timestamp = str(ISOTimestamp.now())
        for account in accounts:
            # include_own: the conversation with ourselves, removed when our own
            # contact is deleted (the contact itself stays, see ContactListModel)
            if not include_own and any(k == str(account.id).lower() for k in keys):
                continue
            for key in keys:
                self.noteOwnConversationRemove(key)
                payload = json.dumps({'contact': key, 'timestamp': timestamp})
                self._sendConversationRemove(account, payload)

    @objc.python_method
    @run_in_green_thread
    def _sendConversationRemove(self, account, payload):
        try:
            self.sendMessage(account, payload, 'application/sylk-api-conversation-remove')
        except Exception as e:
            BlinkLogger().log_error('Cannot send the conversation removal %s: %s' % (payload, e))

    @objc.python_method
    def purgeDeletedConversations(self, uris):
        """Empty the Deleted group of these conversations, for good.

        The other half of the tombstone: everything that was kept back
        goes now -- the rows, the files downloaded from them, the public
        key held for the address -- and the contact comes out of the
        Deleted group. This is the only path in the removal flow that
        destroys anything, and it exists because the user asked for it
        here, on this device.
        """
        targets = [uri for uri in uris if self._canonical_uri(uri)]
        if not targets:
            return
        for uri in targets:
            self.deleted_conversations.pop(self._canonical_uri(uri), None)
        self.purgeConversationsForURIs(targets, reason='deleted permanently')
        for uri in targets:
            self.unfileConversationFromDeleted(uri)

    @objc.python_method
    @run_in_gui_thread
    def unfileConversationFromDeleted(self, uri):
        """Take a conversation's contact out of the Deleted group.

        Out of the group only. The contact itself is left alone: it may be
        one the user made by hand, with a name and a picture they chose,
        and deleting a conversation is not deleting a person.
        """
        contact = self._findContactByCanonicalURI(uri)
        if contact is None:
            return
        from ContactListModel import DELETED_GROUP_ID
        group = self._conversationGroup(DELETED_GROUP_ID, create=False)
        if group is None:
            return
        try:
            if contact in set(group.contacts):
                group.contacts.remove(contact)
                group.save()
        except Exception as e:
            BlinkLogger().log_error('Cannot take %s out of Deleted: %s' % (uri, e))

    @objc.python_method
    def _conversationGroup(self, group_id, create=False):
        """The Messages or Deleted group; only Deleted is made here.

        The Messages group has a maker of its own in
        addContactsToMessagesGroup, and it does more than create the group.
        """
        try:
            return next(group for group in AddressbookManager().get_groups()
                        if group.id == group_id)
        except StopIteration:
            pass
        if not create:
            return None
        try:
            group = Group(id=group_id)
        except DuplicateIDError:
            return None
        group.name = 'Deleted'
        # Below Messages rather than above it: what is in it is what the
        # user has removed, and it stays collapsed until they go looking.
        group.position = 1
        group.expanded = False
        group.save()
        BlinkLogger().log_info('Created the Deleted group')
        return group

    @objc.python_method
    def purgeConversationsForURIs(self, uris, reason='contact deleted'):
        """Erase every trace of one or more addresses.

        Called when a contact goes and its addresses are left belonging to
        nobody. Everything filed under the address goes with it: the open
        conversation, its stored messages, the files downloaded from it,
        the public key held for it, and its place in the conversation
        order. The caller decides which addresses are actually orphaned --
        an address shared with another contact must survive, because the
        messages under it belong to that contact too.
        """
        targets = []
        for uri in uris:
            key = self._canonical_uri(uri)
            if key and key not in targets:
                targets.append(key)
        if not targets:
            return

        BlinkLogger().log_info('Purging %d conversation(s) (%s): %s'
                               % (len(targets), reason, ', '.join(targets)))

        for uri in targets:
            self.closeConversationForURI(uri)

        for uri in targets:
            self.last_message_times.pop(uri, None)
            self.message_previews.pop(self._canonical_uri(uri), None)
            if self.unread_counts.pop(uri, None):
                self._postUnreadChanged(uri, 0)
            self._postConversationOrderChanged(uri)

        self._purgeStoredData(targets)

    @objc.python_method
    def closeConversationForURI(self, uri):
        """Take a conversation off the screen, wherever it is being shown."""
        key = self._canonical_uri(uri)
        if not key:
            return False
        closed = False
        for viewer in list(self.allViewers()):
            if self._canonical_uri(getattr(viewer, 'remote_uri', '')) != key:
                continue
            host = self.windowForViewer(viewer)
            if host is not None:
                try:
                    host.removeViewer_(viewer)
                except Exception as e:
                    BlinkLogger().log_error('Cannot close the conversation with %s: %s'
                                            % (key, e))
            self.viewer_hosts.pop(viewer, None)
            closed = True
        # Whoever was typing at it is not typing at anything the user can
        # see any more, and no timer will fire to say so: the viewer's
        # idle timer goes away with the viewer.
        self.noteComposing(key, False)
        return closed

    @objc.python_method
    @run_in_green_thread
    def _purgeStoredData(self, uris):
        """The part that touches the disc, off the GUI thread.

        Green rather than a plain worker: ChatHistory answers through
        block_on, which only works from a green thread.
        """
        from FileTransferCache import FileTransferCache
        for uri in uris:
            try:
                self.history.delete_messages(remote_uri=uri)
            except Exception as e:
                BlinkLogger().log_error('Cannot delete the messages of %s: %s' % (uri, e))

            try:
                removed = FileTransferCache().purge_peer(uri)
                if removed:
                    BlinkLogger().log_info('Deleted %d downloaded file(s) from %s'
                                           % (removed, uri))
                FileTransferCache().forget_peer(uri)
            except Exception as e:
                BlinkLogger().log_error('Cannot delete the files of %s: %s' % (uri, e))

            if any(uri == str(account.id).lower() for account in AccountManager().get_accounts()
                   if account is not BonjourAccount()):
                continue        # the conversation with ourselves: <account>.pubkey is OUR key, it stays
            key_file = "%s/%s.pubkey" % (self.keys_path, uri)
            try:
                if os.path.exists(key_file):
                    os.remove(key_file)
                    BlinkLogger().log_info('Deleted the public key held for %s' % uri)
            except OSError as e:
                BlinkLogger().log_error('Cannot delete %s: %s' % (key_file, e))

    @objc.python_method
    def openViewerForURI(self, uri):
        """A conversation already open with this address, whatever account
        it sends from, or None.

        Selecting a contact resolves the account from the account popup,
        so without this a user who switches the popup gets a SECOND
        conversation with the same person -- same row, same history, a
        different object behind it. What a click on a row means is the
        conversation they already have, so an open one wins; the popup
        only decides which account a NEW conversation starts on.

        Bonjour is left out: those are addressed by instance id, and two
        neighbours can present the same address.
        """
        key = self._canonical_uri(uri)
        if not key:
            return None
        for viewer in self.allViewers():
            if getattr(viewer, 'account', None) is BonjourAccount():
                continue
            if self._canonical_uri(getattr(viewer, 'remote_uri', '')) == key:
                return viewer
        return None

    @objc.python_method
    def noteUnreadMessage(self, remote_uri, delta=1):
        """Bump the unread count for a conversation and announce it."""
        key = self._canonical_uri(remote_uri)
        if not key:
            return 0
        count = self.unread_counts.get(key, 0) + delta
        self.unread_counts[key] = count
        self._postUnreadChanged(key, count)
        return count

    @objc.python_method
    def clearUnreadMessages(self, remote_uri):
        """Drop the unread badge for a conversation.

        Returns True when there was actually something to clear, which is
        the caller's cue to tell the account's other devices. Deliberately
        does NOT announce by itself: applyConversationRead clears the badge
        too, and a marker echoed straight back to the device that sent it
        is a loop.
        """
        key = self._canonical_uri(remote_uri)
        # The rows are marked read whether or not a counter was standing:
        # the counter is this session's view of what the table already
        # knows, and the two have to agree or the badge comes back on the
        # next launch.
        self.history.mark_conversation_read(remote_uri=str(remote_uri))
        if self.unread_counts.pop(key, None) is None:
            return False
        self._postUnreadChanged(key, 0)
        return True

    @objc.python_method
    def unreadCountForURI(self, remote_uri):
        return self.unread_counts.get(self._canonical_uri(remote_uri), 0)

    @objc.python_method
    def countedUnreadCounts(self):
        """{key: count} of the conversations the Dock badge counts.

        Every one that has messages waiting, less those whose contact is in
        Deleted or Blocked: the contact list shows such a contact nowhere
        else, so its conversation can not be found to be read and would keep
        the badge up for good.
        """
        counts = dict((key, count) for key, count in self.unread_counts.items() if count > 0)
        if not counts:
            return counts
        set_aside = set()
        try:
            from ContactListModel import DELETED_GROUP_ID
            from HistoryManager import BLOCKED_GROUP_KIND, BLOCKED_GROUP_NAME, BLOCKED_GROUP_ID, _find_group
            for group in (_find_group('deleted', 'Deleted', DELETED_GROUP_ID),
                          _find_group(BLOCKED_GROUP_KIND, BLOCKED_GROUP_NAME, BLOCKED_GROUP_ID)):
                if group is None:
                    continue
                for contact in group.contacts:
                    for uri in contact.uris:
                        key = self._canonical_uri(uri.uri)
                        if key:
                            set_aside.add(key)
        except Exception as e:
            BlinkLogger().log_error('Cannot tell which unread conversations are set aside: %s' % e)
        return dict((key, count) for key, count in counts.items() if key not in set_aside)

    @objc.python_method
    def markConversationsRead(self, keys):
        """Mark these conversations read, here and on the other devices.

        What reading each of them would do, minus the reading: the rows go
        read in SQL, the badge goes, and every account with replication
        announces sylk-api-conversation-read, which the server fans out as
        the conversation-read marker the phone clears its own badge on. No
        display notification goes to the senders -- nobody has seen the
        messages. Bonjour conversations have no server and no other device.
        """
        cleared = 0
        announced = 0
        for key in keys:
            if not key:
                continue
            try:
                if not self.clearUnreadMessages(key):
                    continue
            except Exception as e:
                BlinkLogger().log_error('Cannot mark the conversation with %s read: %s' % (key, e))
                continue
            cleared += 1
            account = self.accountForRemoteURI(key)
            if account is None or account is BonjourAccount() or not account.sms.enable_replication:
                continue
            payload = json.dumps({'contact': key, 'device_id': this_device_id()})
            self.noteOwnConversationRead(key)
            self.noteSnapshotRead(account, key)
            self.sendMessage(account, payload, 'application/sylk-api-conversation-read')
            announced += 1
        BlinkLogger().log_info('Marked %d conversation(s) read, %d announced to the other devices'
                               % (cleared, announced))
        return cleared

    @objc.python_method
    def noteMessageAccount(self, account, remote_uri):
        """Record which account a message to or from this person used."""
        key = self._canonical_uri(remote_uri)
        if not key or account is None:
            return
        self.message_accounts[key] = str(account.id)

    @objc.python_method
    def accountForRemoteURI(self, remote_uri):
        """The account this conversation last used, if it is still usable.

        None when nothing is known about the address, or when the account
        it used has since been deleted or disabled -- in which case the
        caller falls back to whatever it would have chosen anyway.
        """
        wanted = self.message_accounts.get(self._canonical_uri(remote_uri))
        if not wanted:
            return None
        try:
            account = AccountManager().get_account(wanted)
        except KeyError:
            return None
        return account if account is not None and account.enabled else None

    @objc.python_method
    def contactMessageURIs(self, contact):
        """A contact's addresses a conversation could run on, in addressbook order.

        Blanks, duplicates (by canonical form) and web links are left out:
        an addressbook entry can carry a homepage, and that is not somewhere
        a message goes.
        """
        uris = []
        seen = set()
        try:
            entries = list(getattr(contact, 'uris', None) or [])
        except Exception:
            return uris
        for entry in entries:
            text = str(getattr(entry, 'uri', '') or '').strip()
            kind = str(getattr(entry, 'type', '') or '').lower()
            if not text or '://' in text or kind in ('url', 'bonjour'):
                continue
            key = self._canonical_uri(text)
            if not key or key in seen:
                continue
            seen.add(key)
            uris.append(text)
        return uris

    @objc.python_method
    def messageURIForContact(self, contact):
        """Which of a contact's addresses a conversation with them runs on.

        Not simply the default address. A person with two addresses is
        talked to over one of them, and the default is a property of the
        address book entry -- it is what a call dials, it syncs to every
        device, and it can be changed by any of them. Opening the
        conversation on it put a reply to a chat held on one address onto
        the other one, with the merged transcript hiding that anything had
        changed.

        So, like the account: whichever address last carried a message
        either way. An address picked in the header wins until a message
        newer than the pick arrives on any of them. The default is only the
        answer for a contact nobody has messaged yet.
        """
        default = str(getattr(contact, 'uri', '') or '')
        # By class name: ContactListModel imports this module.
        if contact is None or type(contact).__name__ == 'BonjourBlinkContact':
            return default
        uris = self.contactMessageURIs(contact)
        if len(uris) < 2:
            return default

        best, best_when = None, None
        for uri in uris:
            when = self.last_message_times.get(self._canonical_uri(uri))
            if when is not None and (best_when is None or when > best_when):
                best, best_when = uri, when

        contact_id = getattr(contact, 'id', None)
        pick = self.message_target_picks.get(contact_id) if contact_id else None
        if pick is not None:
            picked, newest_at_pick = pick
            match = next((uri for uri in uris if self._canonical_uri(uri) == picked), None)
            # Nothing newer than what was known at the pick: it stands.
            stands = best_when is None or (newest_at_pick is not None and best_when <= newest_at_pick)
            if match is not None and stands:
                return match
            # The address was removed from the contact, or a message has
            # moved the conversation on since: the pick is spent.
            self.message_target_picks.pop(contact_id, None)

        return best or default

    @objc.python_method
    def pickMessageURIForContact(self, contact, uri):
        """Remember the address chosen in the header for this contact."""
        contact_id = getattr(contact, 'id', None)
        key = self._canonical_uri(uri)
        if not contact_id or not key:
            return
        newest = None
        for other in self.contactMessageURIs(contact):
            when = self.last_message_times.get(self._canonical_uri(other))
            if when is not None and (newest is None or when > newest):
                newest = when
        self.message_target_picks[contact_id] = (key, newest)

    @objc.python_method
    def adoptAccount(self, viewer, account):
        """Move an open conversation onto the account a message arrived on.

        A reply typed after a message that came in on another account has
        to go back the way it came, or it reaches the peer from an address
        they never wrote to -- and the header would be naming an account
        that has nothing to do with what is on the screen.
        """
        if viewer is None or account is None:
            return
        if getattr(viewer, 'account', None) is account:
            return
        try:
            viewer.setAccount(account)
        except Exception as e:
            BlinkLogger().log_error('Cannot move the conversation with %s to %s: %s'
                                    % (getattr(viewer, 'remote_uri', viewer), account.id, e))

    @objc.python_method
    def isAddressOfViewersContact(self, viewer, remote_uri):
        """Whether remote_uri is listed in the contact of this conversation.

        A viewer can also be matched to a sender by looser rules (the end of a
        phone number, a mention in the notes); those do not count here.
        """
        try:
            contact = viewer.matchingContact()
            return contact is not None and any(same_address(uri, remote_uri) for uri in self.contactMessageURIs(contact))
        except Exception as e:
            BlinkLogger().log_error('Cannot tell whether %s is an address of the contact: %s' % (remote_uri, e))
            return False

    @objc.python_method
    def adoptTarget(self, viewer, remote_uri):
        """Move an open conversation onto the contact's address that wrote.

        A reply goes to the address that wrote last, encrypted with its key,
        as on Sylk Mobile. The caller has checked isAddressOfViewersContact.
        """
        if viewer is None or not remote_uri:
            return
        try:
            viewer.setTarget(remote_uri)
        except Exception as e:
            BlinkLogger().log_error('Cannot move the conversation with %s to %s: %s'
                                    % (getattr(viewer, 'remote_uri', viewer), remote_uri, e))

    @objc.python_method
    def noteComposing(self, remote_uri, flag):
        """Record that the remote party of a conversation is (not) typing.

        Announced only on a change: the sender refreshes its "active" state
        every minute or so for as long as someone keeps typing, and a
        notification per refresh would redraw the contact list for nothing.
        """
        key = self._canonical_uri(remote_uri)
        if not key:
            return
        flag = bool(flag)
        if flag == bool(self.composing_states.get(key, False)):
            return
        if flag:
            self.composing_states[key] = True
        else:
            self.composing_states.pop(key, None)
            # Whoever cleared it owns it now: a deadline left behind would
            # fire later against a state that is already gone.
            self.composing_deadlines.pop(key, None)
        BlinkLogger().log_info('Is-Composing: %s %s' % (key, 'is typing' if flag else 'stopped typing'))
        self.notification_center.post_notification(
            'BlinkComposingStateChanged', sender=self,
            data=NotificationData(key=key, composing=flag))

    @objc.python_method
    def noteComposingIndication(self, remote_uri, flag, refresh=None):
        """An is-composing indication off the wire, whatever is open.

        The one path a typing state takes to the contact rows, and it
        deliberately knows nothing about conversations: someone typing at
        an address is a fact about that address, exactly like the unread
        count beside it. A viewer, when there is one, additionally draws
        it in its own header -- but the row never waits for one to exist,
        because a conversation nobody has opened is precisely when a
        typing indicator is worth something.

        That also means the timeout cannot be left to the viewer, which is
        where it used to live. `refresh` is what the sender promised: the
        state may be believed for that many seconds without hearing again.
        RFC 3994 puts the default at 120, the number used elsewhere here.
        """
        key = self._canonical_uri(remote_uri)
        if not key:
            return
        if not flag:
            self.noteComposing(key, False)
            return

        seconds = refresh if refresh else 120
        self.composing_deadlines[key] = monotonic() + seconds
        self.noteComposing(key, True)
        # Checked a second late so a refresh that arrives exactly on time
        # has already moved the deadline past this one.
        call_later(seconds + 1, self.expireComposing, key)

    @objc.python_method
    def expireComposing(self, key):
        """Drop a typing state nobody refreshed."""
        deadline = self.composing_deadlines.get(key)
        if deadline is None:
            return                      # already cleared
        if monotonic() < deadline:
            return                      # refreshed since; a later check owns it
        self.composing_deadlines.pop(key, None)
        self.noteComposing(key, False)

    @objc.python_method
    def isComposingForURI(self, remote_uri):
        return bool(self.composing_states.get(self._canonical_uri(remote_uri), False))

    @objc.python_method
    def noteLocationSharing(self, remote_uri, flag):
        """Record that the remote party is (not) sharing their location.

        Announced only on a change, exactly like noteComposing: a live
        share ticks every few seconds for as long as it runs, and a
        notification per tick would redraw the contact list for nothing.
        """
        key = self._canonical_uri(remote_uri)
        if not key:
            return
        flag = bool(flag)
        if flag == bool(self.location_sharing_states.get(key, False)):
            return
        if flag:
            self.location_sharing_states[key] = True
        else:
            self.location_sharing_states.pop(key, None)
            # Whoever cleared it owns it: a lease left behind would fire
            # later against a state that is already gone.
            self.location_sharing_deadlines.pop(key, None)
        BlinkLogger().log_info('Location sharing: %s %s'
                               % (key, 'is sharing location' if flag else 'stopped sharing location'))
        self.notification_center.post_notification(
            'BlinkLocationSharingStateChanged', sender=self,
            data=NotificationData(key=key, sharing=flag))

    @objc.python_method
    def noteLocationSharingIndication(self, remote_uri, payload):
        """A location tick off the wire, whatever is open.

        The one path a share takes to the contact rows, and like the
        typing indicator it deliberately knows nothing about
        conversations: someone sharing their location with an address is
        a fact about that address. A conversation nobody has opened is
        precisely when the indicator is worth something -- it is what
        says a pin is waiting to be looked at.

        `payload` is a decoded location payload, or the cleartext
        classification of one we could not decrypt; both carry the action,
        which is all this needs.
        """
        key = self._canonical_uri(remote_uri)
        if not key or not payload:
            return

        action = payload.get('action')
        envelope = payload.get('envelope') or {}

        if action in ('location_stop', 'meeting_end', 'meeting_reject'):
            self.noteLocationSharing(key, False)
            return

        if action == 'location_once' or payload.get('one_shot') or envelope.get('one_shot'):
            seconds = self.LOCATION_SHARING_ONE_SHOT_SECONDS
        elif action in ('location_start', 'location_update'):
            # A trail tick counts as a start: it is proof the share is
            # running, and the origin can easily be one we never saw --
            # a fresh install, or Blink started in the middle of it.
            seconds = self._location_sharing_lease(payload, envelope)
        else:
            # A request, a meet-up handshake: nothing is being shared yet.
            return

        self.location_sharing_deadlines[key] = monotonic() + seconds
        self.noteLocationSharing(key, True)
        # Checked a second late so a tick that arrives exactly on time has
        # already moved the lease past this one.
        call_later(seconds + 1, self.expireLocationSharing, key)

    @objc.python_method
    def _location_sharing_lease(self, payload, envelope=None):
        """How long a live share may be believed on the strength of one tick.

        The idle timeout, shortened by the share's own `expires` when it
        says it ends sooner: a share with two minutes left to run should
        not leave the row lit for five after its last tick.
        """
        seconds = self.LOCATION_SHARING_IDLE_SECONDS
        expires = payload.get('expires') or (envelope or {}).get('expires')
        stamp = self._normalized_timestamp(expires)
        if stamp is None:
            return seconds
        remaining = (stamp - datetime.datetime.utcnow()).total_seconds()
        if remaining <= 0:
            # Already expired on paper, yet here is a tick from it. The
            # tick is the better evidence -- a clock skewed by a few
            # seconds must not make a running share invisible -- so it
            # gets the shortest lease rather than none at all.
            return self.LOCATION_SHARING_ONE_SHOT_SECONDS
        return min(seconds, remaining)

    @objc.python_method
    def expireLocationSharing(self, key):
        """Drop a sharing state no tick renewed."""
        deadline = self.location_sharing_deadlines.get(key)
        if deadline is None:
            return                      # already cleared
        if monotonic() < deadline:
            return                      # renewed since; a later check owns it
        self.location_sharing_deadlines.pop(key, None)
        self.noteLocationSharing(key, False)

    @objc.python_method
    def isSharingLocationForURI(self, remote_uri):
        return bool(self.location_sharing_states.get(self._canonical_uri(remote_uri), False))

    @objc.python_method
    def noteViewer_isComposing_(self, viewer, flag):
        """Route a remote typing state to the contact row and to the host.

        The row is updated whether or not the conversation is currently
        being shown: a host exists only once the user has opened the
        conversation, and someone typing at a conversation nobody has
        opened is exactly the case the row is there to show.

        windowForViewer() returns None for an unhosted viewer, which is why
        this exists at all -- every caller used to dereference it straight
        away.
        """
        self.noteComposing(self.conversationKeyFor(viewer), flag)
        host = self.windowForViewer(viewer)
        if host is None:
            return
        try:
            host.noteView_isComposing_(viewer, flag)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the typing state for %s: %s'
                                    % (getattr(viewer, 'remote_uri', viewer), e))

    @objc.python_method
    def _conversationIsOnScreen(self, account, remote_uri):
        """Whether this conversation is in front of the user right now.

        Asked of the panel host directly, since it is the one that knows
        whether the messages pane is showing and which conversation is
        selected in it; a window host is on screen when it is the key
        window and the conversation is its selected tab.
        """
        key = self._canonical_uri(remote_uri)
        for viewer in self.allViewers():
            # By key, not by address: a Bonjour conversation is asked about
            # under the neighbour's instance id and holds their link-local
            # address, so comparing the two said "not on screen" about the
            # conversation the user was looking at.
            if viewer.account != account or key not in self.viewerKeys(viewer):
                continue
            host = self.windowForViewer(viewer)
            if host is None:
                continue
            try:
                visible = getattr(host, 'isConversationVisible', None)
                if visible is not None:
                    if visible(viewer):
                        return True
                    continue
                window = host.window()
                if (window is not None and window.isKeyWindow()
                        and host.selectedSessionController() is viewer):
                    return True
            except Exception as e:
                BlinkLogger().log_error('Cannot tell whether the conversation with %s '
                                        'is on screen: %s' % (remote_uri, e))
        return False

    @objc.python_method
    def _postUnreadChanged(self, key, count):
        # A journal apply can walk thousands of messages; announcing each one
        # would redraw the contact list thousands of times. The burst
        # collapses into one notification per affected contact at the end,
        # which is a handful.
        if self._inJournalBulk():
            self._unread_changed_during_bulk.add(key)
            return
        total = sum(self.countedUnreadCounts().values())
        self.notification_center.post_notification(
            'BlinkUnreadMessageCountChanged', sender=self,
            data=NotificationData(key=key, count=count, total=total))

    @objc.python_method
    def _flushUnreadChanged(self):
        keys = self._unread_changed_during_bulk
        self._unread_changed_during_bulk = set()
        if not keys:
            return
        BlinkLogger().log_info('Journal sync left unread messages for %d contact(s)' % len(keys))
        for key in keys:
            self._postUnreadChanged(key, self.unread_counts.get(key, 0))

    @objc.python_method
    def _persistLiveMessage(self, account, remote_uri, msgid, call_id, direction,
                            content, content_type, timestamp, metadata=None,
                            unread=False):
        """Store a live message without creating a conversation.

        Mirrors _persist_journal_message: location payloads fold into their
        origin row, everything else is a plain insert. A PGP body is stored
        as ciphertext exactly as the journal path does -- history replay
        decrypts it when the user actually opens the conversation.

        Returns True when a new row was added (i.e. something the user has
        not seen), False for updates and dropped payloads.
        """
        body = content.decode() if isinstance(content, bytes) else (content or '')
        # A teardown signal or a trail tick is the same share still
        # running; only the start of one is a new thing said.
        stamps_conversation_time = True

        # Control plane, not a message: no row, no unread count, no banner.
        if is_otr_wire_text(body):
            BlinkLogger().log_debug('Dropped OTR traffic from %s (no conversation open)'
                                    % remote_uri)
            return False

        if is_file_transfer_notice(content_type, body):
            BlinkLogger().log_debug('Dropped file transfer notice from %s: the transfer comes as its own message'
                                    % remote_uri)
            return False

        encryption = ''
        stripped = body.strip()
        if stripped.startswith('-----BEGIN PGP MESSAGE-----') and stripped.endswith('-----END PGP MESSAGE-----'):
            encryption = 'pgp_encrypted'

        if content_type in FILE_TRANSFER_CONTENT_TYPES:
            self.noteFileTransferURL(account, body)

        if content_type in (LOCATION_CONTENT_TYPE, LEGACY_LOCATION_CONTENT_TYPE):
            payload = None
            # application/sylk-message-metadata is the companion pipeline
            # in its entirety -- a waveform, a reply link, a consumed
            # mark, the note saying which conversation a call recording
            # belongs in. None of them is a location, whatever the name of
            # the constant says, and none is a thing anyone reads.
            inert = content_type == LEGACY_LOCATION_CONTENT_TYPE
            if not inert:
                payload = self._decode_location_payload(str(account.id), body,
                                                        metadata, content_type)
                inert = payload is None
            if inert:
                # Stored verbatim, because each is the ONLY record of
                # something a message needs: losing a reply link turns a
                # reply back into an unrelated remark, losing a waveform
                # leaves a recording with a bare scrub bar for ever, and
                # losing an unknown flavour loses it for the build that
                # would have understood it -- the server relays a fixed
                # field set for a transfer and drops the rest, so there is
                # nowhere else for any of it to come from.
                #
                # Then reported as NOT new, because "stored" is what the
                # caller posts a banner and an unread count on. None of
                # these has a line to put in a banner: a note about a
                # recording the user had just made themselves reached them
                # as "Location", the label this content type wears when it
                # really is one.
                self.history.add_message(
                    msgid, 'sms', str(account.id), remote_uri,
                    direction,
                    remote_uri if direction == 'incoming' else str(account.id),
                    str(account.id) if direction == 'incoming' else remote_uri,
                    str(timestamp), body, content_type, "0",
                    MSG_STATE_DELIVERED if direction == 'incoming' else MSG_STATE_SENT,
                    call_id=call_id or msgid, encryption='', read=1)
                return False            # nothing was said, so nothing is unread
            body = storable_envelope(payload)
            if payload['is_coordinate']:
                row_id = location_bubble_id(payload, msgid)
                if payload['is_update']:
                    self.history.update_message_body(row_id, body,
                                                     merge=merge_location_bodies)
                    return False
                msgid = row_id
            encryption = ''
            stamps_conversation_time = is_notable_action(payload)

        if direction == 'incoming':
            cpim_from, cpim_to = remote_uri, str(account.id)
            status = MSG_STATE_DELIVERED
        else:
            cpim_from, cpim_to = str(account.id), remote_uri
            status = MSG_STATE_SENT

        self.history.add_message(
            msgid, 'sms', str(account.id), remote_uri,
            direction, cpim_from, cpim_to, str(timestamp),
            body, content_type, "0", status,
            call_id=call_id or msgid, encryption=encryption,
            read=0 if (unread and direction == 'incoming') else 1,
        )
        self.noteMessageAccount(account, remote_uri)
        if stamps_conversation_time:
            self.noteMessageTime(remote_uri, timestamp)
        return True

    @objc.python_method
    def _persistUnsupportedLiveMessage(self, account, remote_uri, msgid, call_id,
                                       direction, content, content_type, timestamp):
        """Keep a live message whose type nothing here understands.

        Inert, exactly like its journalled twin: already read, no unread
        count, no reordering of the contact list, and the renderer will
        not draw it. What it buys is that the information exists at all
        when a later build learns what the type means.
        """
        body = content.decode('utf-8', 'replace') if isinstance(content, bytes) else (content or '')
        if direction == 'incoming':
            cpim_from, cpim_to = remote_uri, str(account.id)
            status = MSG_STATE_DELIVERED
        else:
            cpim_from, cpim_to = str(account.id), remote_uri
            status = MSG_STATE_SENT
        self.history.add_message(
            msgid, 'sms', str(account.id), remote_uri,
            direction, cpim_from, cpim_to, str(timestamp),
            body, content_type, "0", status,
            call_id=call_id or msgid, encryption='', read=1)

    @objc.python_method
    def notificationIdentity(self, uri, fallback=None):
        """(name, icon path) to put on a notification about one address.

        The name is the contact's, not the address: a banner saying
        "enry01@sip2sip.info" is the one piece of information the user
        already has. The icon is the contact's own picture and nothing
        else -- the stand-in avatar every unknown address gets would put a
        grey silhouette on every banner, which says less than no picture
        at all.
        """
        name = str(fallback or uri or '')
        icon = None
        controller = None
        try:
            controller = NSApp.delegate().contactsWindowController
            contact = controller.getFirstContactFromAllContactsGroupMatchingURI(str(uri))
        except Exception:
            contact = None
        if contact is None and controller is not None:
            # A Bonjour neighbour is deliberately not an address book
            # entry, and their conversation is keyed by instance id, so the
            # lookup above can never find one: the banner was headed by a
            # UUID -- the one thing about the sender that tells the user
            # nothing. Their row in the Bonjour group knows them.
            try:
                contact = controller.model.getBonjourContactMatchingDeviceId(str(uri))
            except Exception:
                contact = None
        if contact is not None:
            try:
                if contact.name:
                    name = str(contact.name)
            except Exception:
                pass
            try:
                path = contact.avatar.path
                if path and os.path.isfile(path):
                    icon = path
            except Exception:
                icon = None
        # The user's own name for a neighbour wins over the one their
        # machine announces, here as in the contact list and the
        # conversation header -- and the announced name arrives as
        # "Name (computer)", which is two facts where a banner has room
        # for one.
        try:
            from ContactListModel import bonjour_display_name, bonjour_neighbours
            key = str(uri or '')
            if key and key in bonjour_neighbours():
                name = bonjour_display_name(key, fallback) or name
        except Exception as e:
            BlinkLogger().log_debug('Cannot read the name of neighbour %s: %s' % (uri, e))
        return name, icon

    @objc.python_method
    def _notificationBody(self, content, content_type):
        """Short preview for the system notification. Never leaks ciphertext.

        The single place a message becomes banner text, for every path
        that posts one -- the no-conversation-open path here and the open
        but unfocused viewer in SMSViewController. A banner is the one
        place a message is shown without a bubble to draw it, so anything
        whose meaning lives in its markup rather than its characters has
        to be turned into words here or it is shown to the user as wire
        format: a file transfer as its GSMA XML, an HTML message as its
        tags, a location as a JSON envelope.
        """
        from MessageHost import file_transfer_summary
        if content_type == LEGACY_LOCATION_CONTENT_TYPE:
            # None, not a label: this content type CANNOT raise a banner.
            # It is the companion pipeline -- a waveform, a reply link, a
            # consumed mark, the note placing a call recording -- and none
            # of those is a thing anyone reads. Every path that posts a
            # banner already refuses it before reaching here; refusing it
            # again in the one function they all go through is what makes
            # that a property of the program rather than of four call
            # sites agreeing. Callers must skip a None body.
            return None
        try:
            body = content.decode() if isinstance(content, bytes) else (content or '')
        except UnicodeDecodeError:
            return NSLocalizedString("Message", "Label")
        if body.strip().startswith('-----BEGIN PGP MESSAGE-----'):
            return NSLocalizedString("Encrypted message", "Label")
        if content_type == LOCATION_CONTENT_TYPE:
            return NSLocalizedString("Location", "Label")
        # Both spellings of a transfer -- the Sylk JSON envelope and the
        # GSMA RCS FT-HTTP XML -- resolve to the same one-line description
        # of the file. Tried whatever the content type says, because a
        # transfer also reaches here as text/plain from senders that do
        # not label it.
        summary = file_transfer_summary(body)
        if summary is not None:
            return summary.split('\n')[0]
        if content_type == 'text/html':
            from util import html2txt
            body = html2txt(body)
        body = ' '.join(body.split())
        if not body:
            return NSLocalizedString("Message", "Label")
        return body[:120] + ('...' if len(body) > 120 else '')

    @objc.python_method
    def _describe_journal_message(self, msg, direction):
        return ('journal %s id=%s content_type=%s contact=%s timestamp=%s disposition=%s'
                % (direction, msg.get('message_id'), msg.get('content_type'),
                   msg.get('contact'), msg.get('timestamp'), msg.get('disposition')))

    @objc.python_method
    def _journalMessageAlreadyTakenIn(self, msg, account=None):
        """Whether this journal entry is a message we already took in live.

        The journal carries everything, including what arrived over the
        wire while the app was running -- so every message received during
        a conversation comes back on the next timer tick. It is the same
        message: already stored, already on screen, quite possibly already
        read. Counting it again is how a chat that was read minutes ago
        ends with "3 messages received while you were away".

        The live path records each id it accepts in seen_message_ids (it
        uses the same ring to drop a sender's retransmission), so the id
        being in there means this device has already had the message
        through the front door. Peeked at, not recorded: a journal entry
        must not be able to make a later live message look like a repeat.
        """
        return bool(msg.get('message_id')) and self._seenKey(msg['message_id'], account) in self.seen_message_ids

    @objc.python_method
    def _journal_message_is_notable(self, account, msg):
        """Return True iff a journaled incoming message should bump the
        unread badge on the SMS tab.

        Mirrors what actually renders in the conversation: plain text
        always counts; for a location payload only a coordinate *origin*
        tick produces a visible bubble. Trail ticks merely refresh an
        existing bubble, the coordinate-free signals leave a system-note
        breadcrumb, and every other metadata flavour (rotation /
        consumed / label / reply / caregiver / …) and control/sync
        message is dropped without rendering — none of those should
        increment the counter.

        OTR wire traffic is excluded for the same reason: it arrives as
        text/plain but is addressed to the OTR implementation, not to a
        reader. _persist_journal_message drops it without making a row,
        so counting it here badges a conversation that gained nothing and
        announces "15 messages received while you were away" for what was
        a handshake.
        """
        if self._journalMessageAlreadyTakenIn(msg, account):
            return False

        if is_otr_wire_text(msg.get('content')):
            return False

        if is_file_transfer_notice(msg.get('content_type'), msg.get('content')):
            return False

        content_type = msg['content_type']
        if content_type in ('text/plain', 'text/html') + FILE_TRANSFER_CONTENT_TYPES:
            return True
        if content_type == LEGACY_LOCATION_CONTENT_TYPE:
            # The companion pipeline. Every flavour of it is a note ABOUT
            # some other message -- a waveform, a reply link, a recording's
            # address -- and not one of them is a thing the user reads, so
            # none of them is ever counted or announced.
            return False
        if content_type != LOCATION_CONTENT_TYPE:
            return False
        # From the cleartext envelope only: deciding whether a tick bumps
        # the unread counter must not cost a decrypt, since this is asked
        # of every location entry a journal replays. An entry that cannot
        # be classified without a key (a legacy armoured envelope) is not
        # notable -- a share whose origin is unreadable has no bubble to
        # count, and guessing otherwise would badge a conversation that
        # shows nothing.
        summary = envelope_summary(msg['content'], msg.get('metadata'), content_type)
        return bool(summary and summary['is_notable'])

    @objc.python_method
    def _persist_unhandled_journal_message(self, account, msg):
        """Store a journal entry whose content type nothing here handles.

        Verbatim and inert: it becomes a row with its own content type,
        already read, and it never counts towards unread or moves the
        conversation up the list. The renderer refuses to draw anything
        it does not recognise (is_renderable_content_type), so an
        unknown row costs a little disk and nothing else -- and a later
        build that learns the type finds the history intact.
        """
        direction = msg.get('direction') or 'incoming'
        contact = msg.get('contact')
        if not contact:
            return
        if direction == 'incoming':
            cpim_from, cpim_to = contact, str(account.id)
            status = MSG_STATE_DELIVERED
        else:
            cpim_from, cpim_to = str(account.id), contact
            status = MSG_STATE_SENT
        try:
            self.history.add_message(
                msg['message_id'], 'sms', str(account.id), contact,
                direction, cpim_from, cpim_to, msg['timestamp'],
                msg.get('content') or '', msg['content_type'], "0", status,
                call_id=msg['message_id'], encryption='', read=1)
        except Exception as e:
            BlinkLogger().log_error('Cannot store unhandled %s message %s: %s'
                                    % (msg.get('content_type'), msg.get('message_id'), e))

    @objc.python_method
    def _persist_journal_message(self, account, msg, direction, status, encryption,
                                 cpim_from, cpim_to, unread=False):
        """Insert (or fold) a journal message into chat_messages.

        Behaves like a pass-through to history.add_message except for
        location payloads, where it folds every trail tick into the
        share's origin row by keying on the envelope's ``sessionId`` and
        routing update ticks through history.update_message_body. Result:
        one row per share holding the latest known position, regardless
        of how many ticks the journal hands us, plus one row per
        lifecycle signal so its breadcrumb survives a reload.

        The stored body is always the v1-shaped envelope with the
        coordinates decrypted in place (see storable_envelope): Blink's
        chat_messages has no metadata column, and a row that carries its
        own envelope replays without the private key. Coordinate ticks
        whose blob we can't decrypt are dropped on the floor —
        persisting opaque ciphertext only bloats history and renders
        nothing.
        """
        body = msg['content']
        content_type = msg['content_type']
        msgid = msg['message_id']
        # Whether this moves the conversation up the contact list. A trail
        # tick is the same share still running, not a new thing said, and
        # stamping the time on every one of them kept shoving the contact
        # back to the top every few seconds for as long as someone walked.
        stamps_conversation_time = True

        # OTR wire traffic that reached the journal before the no-journal
        # header existed. The session that could open it is long gone, so
        # storing it only guarantees a wire dump in some future replay.
        if is_otr_wire_text(body):
            BlinkLogger().log_debug('Dropped journalled OTR traffic %s' % msgid)
            self._resolvePendingSave(msgid)
            return

        # The server's plain text notice of a file transfer: the transfer is its own entry.
        if is_file_transfer_notice(content_type, body):
            BlinkLogger().log_debug('Dropped journalled file transfer notice %s' % msgid)
            self._resolvePendingSave(msgid)
            return

        if content_type in FILE_TRANSFER_CONTENT_TYPES:
            self.noteFileTransferURL(account, body)

        metadata = msg.get('metadata')
        related_msg_id = related_action = category = None
        store_metadata = None

        if content_type == LEGACY_LOCATION_CONTENT_TYPE:
            # Companion metadata: stored verbatim, and it does not move
            # the conversation up the contact list. It is not a location
            # and there is nothing here to classify.
            stamps_conversation_time = False
        elif content_type == LOCATION_CONTENT_TYPE:
            # NOTHING IS DECRYPTED HERE. The tick is stored exactly as it
            # arrived and classified from its cleartext envelope, so a
            # journal of thousands of trail ticks costs no PGP work at all
            # -- coordinates are opened once, by whatever draws the bubble.
            # Folding ticks into one row per share used to require the
            # opposite: decrypt every tick at write time, which is what
            # made a backfill of 5000 entries take four minutes and hold
            # the GIL throughout.
            summary = envelope_summary(body, metadata, content_type)
            if summary is None:
                # Either a metadata flavour that is not a location tick,
                # or a legacy body whose whole envelope is armoured and so
                # cannot be classified without a key. Stored verbatim
                # either way: the journal offers this entry once, the
                # cursor moves past it, and whatever understands it later
                # -- the renderer, or a future build -- finds it intact.
                stamps_conversation_time = False
            else:
                related_msg_id = summary['session_id']
                related_action = summary['action']
                category = summary['category']
                store_metadata = summary['store_metadata'] or None
                stamps_conversation_time = summary['is_notable']
                # One row per tick, each under its own message id. The
                # renderer groups them by related_msg_id and accumulates
                # the trail as it walks, which it already does for ticks
                # that arrive live after a bubble is on screen.
                if not summary['is_coordinate']:
                    # A coordinate-free signal carries no ciphertext, so
                    # it must not claim the lock that tells a reader to
                    # decrypt before rendering.
                    encryption = ''

        self.history.add_message(
            msgid, 'sms', str(account.id), msg['contact'],
            direction, cpim_from, cpim_to, msg['timestamp'],
            body, content_type, "0", status,
            call_id=msg['message_id'], encryption=encryption,
            read=0 if (unread and direction == 'incoming') else 1,
            metadata=store_metadata, related_msg_id=related_msg_id,
            related_action=related_action, category=category,
        )
        self.noteMessageAccount(account, msg['contact'])
        if stamps_conversation_time:
            self.noteMessageTime(msg['contact'], msg['timestamp'])

    # Transfers this device uploaded to its OWN address -- call
    # recordings. The server broadcasts a transfer to every device of the
    # account including the one that sent it, and for these the echo
    # cannot fold into the row we already wrote: ours is filed under the
    # person on the call, the echo is addressed to us at both ends.
    ownSelfTransfers = set()

    @objc.python_method
    def noteOwnSelfTransfer(self, transfer_id):
        if transfer_id:
            self.ownSelfTransfers.add(str(transfer_id))

    # Conversation-read markers this device has just sent, canonical contact
    # -> send times, oldest first. The server fans the marker out to every
    # device of the account, this one included. The payload carries the
    # sender's device_id, which settles it; the send times are for a marker
    # without one (a server that rebuilds the body). Each send accounts for
    # one echo.
    ownConversationReads = {}
    OWN_CONVERSATION_READ_TTL = 30

    @objc.python_method
    def noteOwnConversationRead(self, contact):
        key = self._canonical_uri(contact)
        if key:
            self.ownConversationReads.setdefault(key, []).append(time.monotonic())

    @objc.python_method
    def _conversationReadDevice(self, content):
        """The device_id a conversation-read marker was sent from, if any."""
        text = (content or '').strip()
        if not text.startswith('{'):
            return None
        try:
            value = json.loads(text).get('device_id')
        except (TypeError, ValueError, AttributeError):
            return None
        return bare_instance_id(value) or None

    @objc.python_method
    def _isEchoOfOwnConversationRead(self, content):
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'replace')
        device = self._conversationReadDevice(content)
        key = self._canonical_uri(self._conversationReadContact(content))

        pending = self.ownConversationReads.get(key, []) if key else []
        if pending:
            horizon = time.monotonic() - self.OWN_CONVERSATION_READ_TTL
            pending = [t for t in pending if t >= horizon]

        if device:
            echo = device == this_device_id()
        else:
            echo = bool(pending)

        if echo and pending:
            pending.pop(0)
        if key:
            if pending:
                self.ownConversationReads[key] = pending
            else:
                self.ownConversationReads.pop(key, None)
        return echo

    # transfer id -> the conversation that transfer belongs in, learned
    # from a call_recording note. Held because the note and the transfer
    # are separate messages that can cross: whichever lands first waits
    # here for the other.
    callRecordingParties = {}

    @objc.python_method
    def noteCallRecording(self, account, content):
        """Take in a call_recording note, and place its recording.

        The note says which conversation a transfer belongs in, sealed to
        this account's own key. Undecryptable is a no-op: every device of
        an account holds that key, so a note we cannot open is not ours to
        act on.

        Returns True when the body WAS such a note, so the caller knows it
        has been dealt with.
        """
        account_id = str(getattr(account, 'id', account) or '')
        try:
            note = call_recording_metadata(
                content, decrypt=lambda armour: self._decrypt_pgp_for_account(account_id, armour))
        except Exception as e:
            BlinkLogger().log_error('Cannot read a call recording note: %s' % e)
            return False
        if note is None:
            return False

        transfer_id = note['transfer_id']
        party = note['uri']
        self.callRecordingParties[transfer_id] = party
        self._syncLog()('Recording %s belongs to the conversation with %s'
                               % (transfer_id, party))
        # The transfer may already be here, filed under our own address --
        # the two messages cross, and the note is not always the first to
        # land. Moving is only ever needed on a device that did not make
        # the recording: the one that did wrote the row under the party
        # before the upload started, and its echo was refused by the
        # unique index on (msgid, local_uri, remote_uri) as soon as this
        # placed it there.
        try:
            # Async: this is reached from the GUI thread on a live note,
            # and nothing here waits for the answer -- except the one
            # thing only the move knows. A transfer that arrived before
            # its note was filed under our own address with the
            # conversation clock deliberately left alone; moving the row
            # does not stamp the conversation it arrives in, and no later
            # message will. Left unstamped the recording sits in the right
            # chat, playable, in a conversation that never rose in the
            # list -- which from the list is a recording that never came.
            self.history.move_message_async(
                transfer_id, account_id, account_id, party,
                moved=lambda when: self._noteRecordingArrived(party, when))
        except Exception as e:
            BlinkLogger().log_error('Cannot place recording %s: %s' % (transfer_id, e))
        return True

    @objc.python_method
    @run_in_gui_thread
    def _noteRecordingArrived(self, party, when):
        """Stamp the conversation a moved recording landed in.

        On the GUI thread because the move answers on the database one,
        and the contact list is not the database thread's to touch.
        """
        try:
            self.noteMessageTime(party, when)
        except Exception as e:
            BlinkLogger().log_error('Cannot stamp the conversation with %s: %s'
                                    % (party, e))

    @objc.python_method
    def _redirectToRecordingParty(self, msg):
        """File a journalled transfer by the conversation a note named.

        A call recording is uploaded from an account to itself -- the
        server refuses an upload claiming any other sender, and nobody but
        the recorder should receive it -- so the entry the journal hands
        back names us at both ends. `contact` is what every path below
        uses to decide which conversation a message belongs to, so it is
        corrected here, once, rather than in each of them.

        Corrected BEFORE the row is written, which is what makes the
        recording device's copy free: the echo then carries the same
        (msgid, local_uri, remote_uri) as the row that device already
        wrote, and the unique index refuses it instead of drawing the
        recording a second time in a conversation with ourselves.
        """
        try:
            if msg.get('content_type') not in FILE_TRANSFER_CONTENT_TYPES:
                return
            transfer_id = str(msg.get('message_id') or '')
            party = self.callRecordingParties.get(transfer_id)
            if not party or party == msg.get('contact'):
                return
            self._syncLog()('Transfer %s belongs to the conversation with %s, '
                                   'not %s' % (transfer_id, party, msg.get('contact')))
            msg['contact'] = party
        except Exception as e:
            BlinkLogger().log_error('Cannot place a recording: %s' % e)

    @objc.python_method
    def _isJournalEchoOfOwnTransfer(self, account, msg):
        """A journalled copy of a transfer THIS device uploaded to its own account.

        The journal path's counterpart of the check the live path makes
        ("Swallowed the echo of our own transfer"). Without it the journal
        filed the server's copy under our own address -- the note that
        would redirect it reaches the server after the upload, so it comes
        second -- and a conversation with ourselves that happened to be
        open drew it straight away. In memory, so it covers this run only;
        ChatHistory.add_message refuses the row after a restart too.
        """
        try:
            if msg.get('content_type') not in FILE_TRANSFER_CONTENT_TYPES:
                return False
            if str(msg.get('contact') or '') != str(account.id):
                return False
            transfer_id = str(msg.get('message_id') or '')
            if transfer_id not in self.ownSelfTransfers:
                return False
            self._syncLog()('Swallowed the journal echo of our own transfer %s' % transfer_id)
            return True
        except Exception as e:
            BlinkLogger().log_error('Cannot check for the echo of our own transfer: %s' % e)
            return False

    @objc.python_method
    def syncIncomingMessage(self, account, msg, last_id=None):
        if msg.get('content_type') == LEGACY_LOCATION_CONTENT_TYPE \
                and self.noteCallRecording(account, msg.get('content')):
            # A note about a recording, not a message: it places a bubble
            # and is never one itself.
            pass
        if self._isJournalEchoOfOwnTransfer(account, msg):
            return
        self._redirectToRecordingParty(msg)
        direction = 'incoming'
        BlinkLogger().log_debug(self._describe_journal_message(msg, direction))
        if not self._inJournalBulk():
            # bulk apply has its own progress counter; tracking every save
            # here only adds dict churn and a log line per message
            self.pendingSaveMessage[msg['message_id']] = True

        if 'display' not in msg['disposition']:
            status = MSG_STATE_DISPLAYED
        else:
            status = MSG_STATE_DELIVERED

        content = msg['content'] or ''
        if content.startswith('-----BEGIN PGP MESSAGE-----') and content.endswith('-----END PGP MESSAGE-----'):
            encryption = 'pgp_encrypted'
        else:
            encryption = ''

        if not last_id:
            BlinkLogger().log_debug('journal incoming id=%s -> persist only (backfill, no last_id)' % msg['message_id'])
            unread = self._journalMessageIsUnread(account, msg, status)
            self._persist_journal_message(
                account, msg, direction, status, encryption,
                cpim_from=msg['contact'], cpim_to=str(account.id),
                unread=unread,
            )
            if unread:
                self.noteUnreadMessage(msg['contact'])
            return

        # Only open windows for messages newer than one week. For older entries
        # without an existing viewer we persist directly to history and skip the
        # GUI hop — scroll_back_in_time at the end of syncConversations will
        # surface them when the user opens the conversation.
        # A journalled message NEVER creates a conversation. Replicated
        # history is caught up into the database; the user opens a contact to
        # see it. Messages still reach a conversation that is already open.
        create_if_needed = False
        if not self._hasViewerFor(msg['contact'], account):
            BlinkLogger().log_debug('journal incoming id=%s -> persist only (no open conversation)'
                                    % msg['message_id'])
            unread = self._journalMessageIsUnread(account, msg, status)
            self._persist_journal_message(
                account, msg, direction, status, encryption,
                cpim_from=msg['contact'], cpim_to=str(account.id),
                unread=unread,
            )
            if unread:
                self.noteUnreadMessage(msg['contact'])
            return

        BlinkLogger().log_debug('journal incoming id=%s -> present in GUI (create_if_needed=%s, notable=%s)'
                                % (msg['message_id'], create_if_needed, self._journal_message_is_notable(account, msg)))
        self._presentJournalIncomingMessage(account, msg, status, create_if_needed)

    @objc.python_method
    def _conversationReadContact(self, content):
        """The contact a conversation-read marker refers to.

        Two shapes in the wild: this client sends {"contact": "..."} while
        the journal replays a bare address, the same convention
        sylk-conversation-remove uses. Accepting only the JSON one meant
        every marker arriving through replication was discarded -- which is
        precisely the path that matters, since it is another device telling
        us what it read.
        """
        text = (content or '').strip()
        if not text:
            return None
        if text.startswith('{'):
            try:
                value = json.loads(text).get('contact')
            except (TypeError, ValueError):
                return None
            return str(value).strip() if value else None
        return text if '@' in text else None

    @objc.python_method
    def applyConversationRead(self, account, content):
        """Another of my devices read this conversation, so this one has too.

        The contact is in the PAYLOAD, not in the addressing. This message
        travels from my account to my account, so the To header names me --
        going by the addressing would clear the badge on myself and leave
        the contact's untouched, which is why this never worked.
        """
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'replace')
        contact = self._conversationReadContact(content)
        if not contact:
            BlinkLogger().log_error('Cannot read the conversation-read payload %r' % content)
            return

        self._syncLog(account)('Conversation with %s was read on another device' % contact)
        self.clearUnreadMessages(contact)
        # what a first sync still has to insert of it is read too
        self.noteSnapshotRead(account, contact)

        # If this device has the conversation open, settle it there too: the
        # receipts are owed by the account, not by the device, and another
        # device has already sent them.
        for viewer in self.allViewers():
            if viewer.account == account and viewer.remote_uri == contact:
                try:
                    viewer.messages_read()
                    host = self.windowForViewer(viewer)
                    if host is not None:
                        host.noteNoMessageForSession_(viewer)
                except Exception as e:
                    BlinkLogger().log_error('Cannot settle the read conversation %s: %s'
                                            % (contact, e))

    @objc.python_method
    def _journalMessageIsUnread(self, account, msg, status):
        """Whether a journalled message is one the user has still to read.

        Catching up replicated history is still the arrival of messages the
        user has not read -- they were simply delivered while this device
        was away. Only the ones that actually render count, which is what
        _journal_message_is_notable decides; a location trail tick or a
        control message must not inflate the badge.

        Asked BEFORE the row is written, so the row can be stored unread
        and the badge can be rebuilt from the table at the next launch
        instead of living only in this process.
        """
        if status == MSG_STATE_DISPLAYED:
            return False
        try:
            return bool(self._journal_message_is_notable(account, msg))
        except Exception as e:
            BlinkLogger().log_error('Cannot tell whether journal message %s is unread: %s'
                                    % (msg.get('message_id'), e))
            return False

    @objc.python_method
    def _parseMessageRemoval(self, content):
        """The target message id and its contact out of a removal payload.

        The body is JSON -- {"contact": ..., "message_id": ...} -- and it
        arrives as bytes off the wire and as a string (occasionally already
        decoded into a dict) out of the journal, so all three are accepted
        here rather than at each call site. Returns (None, None) when the
        payload cannot be read; a removal nobody can parse must not take a
        guessed id down with it.
        """
        if content is None:
            return None, None
        payload = content
        if isinstance(payload, bytes):
            try:
                payload = payload.decode()
            except UnicodeDecodeError as e:
                BlinkLogger().log_error('Cannot decode a message removal: %s' % e)
                return None, None
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError) as e:
                BlinkLogger().log_error('Cannot parse the message removal %s: %s'
                                        % (payload[:200], e))
                return None, None
        if not isinstance(payload, dict):
            return None, None
        target_id = payload.get('message_id')
        return (target_id or None), payload.get('contact')

    @objc.python_method
    def applyMessageRemoval(self, account, target_id, contact, viewer=None):
        """Take a removed message off the screen and mark it removed.

        The live notice and the journalled copy both land here. MARKED,
        not deleted: this removal was performed somewhere else -- another
        device of the user's, or the peer -- and what it is entitled to do
        is hide the message. The row keeps its body and the transfer keeps
        its file, so the conversation can be restored whole from the
        Deleted group; deleting is what the user does on this device, and
        it goes through ChatHistory.delete_message instead.

        The marking is the part that must always happen -- it is what
        keeps the message gone across a restart -- and it is done on
        whatever thread we are on. The transcript is only touched when the
        conversation happens to be open, and on the GUI thread, because a
        journal page is applied off it.

        `viewer` is for a caller that has already found the conversation by
        a better key than an address. Without it the fallback matches on the
        contact's address, which is right for a SIP conversation and wrong
        for a Bonjour one -- those are addressed by instance id, and the
        link-local address a neighbour is answering on today is not what
        their conversation is filed under.
        """
        self.history.tombstone_message(target_id)
        if contact:
            self.refreshMessagePreview(contact)
        if viewer is None and contact:
            viewer = self._viewerForContact(account, contact)
        if viewer is not None:
            self._markMessageRemovedInViewer(viewer, target_id)

    @objc.python_method
    def applyMessagesBulkDelete(self, account, content, source):
        """Erase what a bulk delete made on another device of the account asks for.

        Spec: sylk-mobile docs/messages/sylk-messages-bulk-delete.md. Criteria only:
        one type, a contact and a period are all required, or it is ignored. Rows are
        erased rather than tombstoned, and nothing is kept for messages that come later.
        """
        if account is None or account is BonjourAccount():
            return
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'replace')
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            payload = None
        criteria = bulk_delete_criteria(payload)
        if criteria is None:
            BlinkLogger().log_warning('Bulk delete for %s (%s) ignored, its criteria are missing or too broad: %r'
                                      % (account.id, source, str(content)[:300]))
            return
        device = str(payload.get('device_id') or '')
        bulk_id = payload.get('bulk_delete_id') or '?'
        if device and device == str(this_device_id() or ''):
            BlinkLogger().log_debug('Own bulk delete %s echoed back, ignored' % bulk_id)
            return
        label = bulk_delete_label(criteria)
        try:
            deferred = self.history.bulk_delete(str(account.id), criteria,
                                                files=payload.get('files', True) is not False,
                                                cascade=payload.get('cascade') is True)
        except Exception as e:
            BlinkLogger().log_error('Bulk delete %s for %s failed: %s' % (bulk_id, account.id, e))
            return

        def done(result):
            removed, conversations = result
            BlinkLogger().log_info('Bulk delete %s: erased %d rows of %s (%s) on request of %s, %s'
                                   % (bulk_id, removed, account.id, label, device or 'another device', source))
            if removed:
                self._messagesBulkDeleted(account, criteria['contact'], conversations)

        def failed(failure):
            BlinkLogger().log_error('Bulk delete %s for %s failed: %s' % (bulk_id, account.id, failure.getErrorMessage()))

        deferred.addCallbacks(done, failed)

    @objc.python_method
    def sendMessagesBulkDelete(self, account, payload):
        """Ask the other devices of the account to erase what a Data manager deletion here erased.

        Sent to the server API from the account to itself, without CPIM: the server keeps it in
        the journal and relays application/sylk-messages-bulk-delete to every device, this one
        included (skipped by its device id in applyMessagesBulkDelete). Returns whether it went.
        """
        if account is None or account is BonjourAccount() or not account.enabled:
            return False
        if not account.sms.enable_replication:
            BlinkLogger().log_info('[data] Bulk delete not announced: %s does not replicate messages to other devices' % account.id)
            return False
        from DataManage import criteria_label
        BlinkLogger().log_info('[data] Announcing the bulk delete %s (%s) to the other devices of %s'
                               % (payload['bulk_delete_id'], criteria_label(payload['criteria']), account.id))
        self._sendApiRequest(account, json.dumps(payload), 'application/sylk-api-messages-bulk-delete')
        return True

    @objc.python_method
    def sendMessageRemoveForMessage(self, account, contact, msgid):
        """Remove one message on the server and the account's other devices, as a delete in the
        conversation does, without a conversation open. Returns whether it was sent."""
        if account is None or account is BonjourAccount() or not account.enabled or not msgid or not contact:
            return False
        recipient = str(contact)
        for scheme in ('sips:', 'sip:'):
            if recipient.lower().startswith(scheme):
                recipient = recipient[len(scheme):]
        self._sendApiRequest(account, msgid, 'application/sylk-api-message-remove', recipient)
        return True

    @objc.python_method
    @run_in_green_thread
    def _sendApiRequest(self, account, content, content_type, recipient=None):
        try:
            self.sendMessage(account, content, content_type, recipient=recipient)
        except Exception as e:
            BlinkLogger().log_error('Cannot send %s for %s: %s' % (content_type, account.id, e))

    @objc.python_method
    @run_in_gui_thread
    def messageDeletedInDataManager(self, account, contact, msgid):
        """A message the Data manager deleted: off the open conversation and out of its preview."""
        viewer = self._viewerForContact(account, contact) if account is not None else None
        if viewer is not None and msgid:
            self._markMessageRemovedInViewer(viewer, msgid)
        self.refreshMessagePreview(contact)

    @objc.python_method
    def messagesDeletedInDataManager(self, account, contact, conversations):
        """Rows the Data manager erased: the open conversation reloads, previews and badges follow."""
        self._messagesBulkDeleted(account, contact, conversations)

    @objc.python_method
    @run_in_gui_thread
    def transferFetchedInDataManager(self, account, contact, msgid):
        """A file the Data manager downloaded: an open conversation showing its bubble picks it up from
        the cache at once (the file is here now, so this asks nothing of the network)."""
        viewer = self._viewerForContact(account, contact)
        controller = getattr(viewer, 'chatViewController', None) if viewer is not None else None
        if controller is None or not hasattr(controller, 'bubbleDidRequestDownload'):
            return
        try:
            controller.bubbleDidRequestDownload(msgid)
        except Exception as e:
            BlinkLogger().log_error('Cannot show the downloaded file of %s: %s' % (msgid, e))

    @objc.python_method
    @run_in_gui_thread
    def _messagesBulkDeleted(self, account, contact, conversations):
        viewer = self._viewerForContact(account, contact)
        if viewer is not None:
            try:
                viewer._restart_history(NSLocalizedString("Loading messages...", "Label"))
            except Exception as e:
                BlinkLogger().log_error('Cannot reload the conversation with %s: %s' % (contact, e))
        for uri in conversations:
            self.refreshMessagePreview(uri)
        self.reloadConversationState()

    @objc.python_method
    def _viewerForContact(self, account, contact):
        """The open viewer for a contact, or None if nobody has it open.

        Matched canonically: a removal carries whatever the device that
        sent it called the contact, while the viewer holds the address the
        messages themselves came in on.
        """
        key = self._canonical_uri(contact)
        if not key:
            return None
        account_id = str(account.id) if account is not None else None
        for viewer in self.allViewers():
            viewer_account = getattr(viewer, 'account', None)
            if account_id is not None and viewer_account is not None:
                if str(viewer_account.id) != account_id:
                    continue
            if key in self.viewerKeys(viewer):
                return viewer
        return None

    @objc.python_method
    def viewerKeys(self, viewer):
        """Every key one open conversation answers to.

        remote_uri is the address the messages came in on; it is NOT what a
        Bonjour conversation is filed under. A neighbour is keyed by their
        instance id everywhere it matters -- history, the transfer cache,
        the unread badge -- so a lookup by that key has to find the open
        viewer too. It did not, which is how a file arriving from a
        neighbour whose conversation was open in front of the user was
        filed as unread, announced in a banner, and never drawn.
        """
        keys = set()
        for value in (getattr(viewer, 'remote_uri', None),
                      getattr(viewer, 'instance_id', None)):
            key = self._canonical_uri(value)
            if key:
                keys.add(key)
        try:
            key = self._canonical_uri(viewer.conversation_peer_uri())
        except Exception:
            key = ''
        if key:
            keys.add(key)
        return keys

    @objc.python_method
    def conversationKeyFor(self, viewer):
        """The key this viewer's rows and badge are filed under."""
        try:
            key = str(viewer.conversation_peer_uri() or '')
        except Exception:
            key = ''
        return key or str(getattr(viewer, 'remote_uri', '') or '')

    @objc.python_method
    @run_in_gui_thread
    def _markMessageRemovedInViewer(self, viewer, target_id):
        try:
            viewer.chatViewController.markMessage(target_id, 'deleted')
        except Exception as e:
            BlinkLogger().log_error('Cannot mark message %s as deleted: %s' % (target_id, e))

    @objc.python_method
    def _hasViewerFor(self, remote_uri, account):
        # allViewers() rather than a scan of self.windows: once conversations
        # can be hosted by the drawer instead of a window, a window-only scan
        # would report "no viewer" and silently divert live messages into
        # persist-only.
        for viewer in self.allViewers():
            if viewer.account == account and viewer.remote_uri == remote_uri:
                return True
        return False

    @objc.python_method
    @run_in_gui_thread
    def _presentJournalIncomingMessage(self, account, msg, status, create_if_needed):
        direction = 'incoming'
        # Per-message journal log; demoted to debug because a single sync
        # batch can deliver thousands of these and each line was being
        # fanned out to the GUI Activity panel via run_in_gui_thread.
        BlinkLogger().log_debug('Sync %s %s message %s with %s' % (msg['direction'], status, msg['message_id'], msg['contact']))

        sender_uri = SIPURI.parse(str('sip:%s' % msg['contact']))
        # History sync / replication replay must never raise the window — these
        # are past messages being caught up, not live arrivals. The window is
        # still created when recent (create_if_needed) and the unread badge is
        # set below; it just must not steal focus. note_new_message=False.
        viewer = self.getWindow(sender_uri, msg['contact'], account, create_if_needed=create_if_needed, note_new_message=False, is_replication_message=False)
        if viewer is None:
            return

        sender_identity = ChatIdentity(sender_uri, viewer.display_name)

        # create_if_needed is always False now -- a journalled message never
        # creates a conversation -- so testing it here meant the badge could
        # never fire for a journalled message at all. What matters is whether
        # the message is one the user has not seen; the host decides whether
        # the conversation is on screen and therefore already read.
        if status != MSG_STATE_DISPLAYED and self._journal_message_is_notable(account, msg):
            self.windowForViewer(viewer).noteNewMessageForSession_(viewer)

        window = self.windowForViewer(viewer).window()
        viewer.gotMessage(sender_identity, msg['message_id'], msg['message_id'], direction, (msg['content'] or '').encode(), msg['content_type'], is_replication_message=False, window=window, cpim_imdn_events=msg['disposition'], imdn_timestamp=msg['timestamp'], account=account, from_journal=True, status=status, metadata=msg.get('metadata'))

        if create_if_needed:
            self.noteViewer_isComposing_(viewer, False)

    @objc.python_method
    def syncOutgoingMessage(self, account, msg, last_id=None):
        if msg.get('content_type') == LEGACY_LOCATION_CONTENT_TYPE \
                and self.noteCallRecording(account, msg.get('content')):
            pass
        if self._isJournalEchoOfOwnTransfer(account, msg):
            return
        self._redirectToRecordingParty(msg)
        direction = 'outgoing'
        BlinkLogger().log_debug(self._describe_journal_message(msg, direction))

        if not self._inJournalBulk():
            self.pendingSaveMessage[msg['message_id']] = True

        if msg['state'] == 'delivered':
            state = MSG_STATE_DELIVERED
        elif msg['state'] == 'displayed':
            state = MSG_STATE_DISPLAYED
        elif msg['state'] == 'failed':
            state = MSG_STATE_FAILED
        else:
            state = MSG_STATE_SENT

        content = msg['content'] or ''
        if content.startswith('-----BEGIN PGP MESSAGE-----') and content.endswith('-----END PGP MESSAGE-----'):
            encryption = 'pgp_encrypted'
        else:
            encryption = ''

        if not last_id:
            BlinkLogger().log_debug('journal outgoing id=%s -> persist only (backfill, no last_id)' % msg['message_id'])
            self._persist_journal_message(
                account, msg, direction, state, encryption,
                cpim_from=str(account.id), cpim_to=msg['contact'],
            )
            return

        # Only open windows for messages newer than one week. Older replicated
        # outgoing messages with no open viewer are persisted directly so we
        # don't pay the GUI-thread cost for every entry in the journal.
        # A journalled message NEVER creates a conversation. Replicated
        # history is caught up into the database; the user opens a contact to
        # see it. Messages still reach a conversation that is already open.
        create_if_needed = False
        if not self._hasViewerFor(msg['contact'], account):
            BlinkLogger().log_debug('journal outgoing id=%s -> persist only (no open conversation)'
                                    % msg['message_id'])
            self._persist_journal_message(
                account, msg, direction, state, encryption,
                cpim_from=str(account.id), cpim_to=msg['contact'],
            )
            return

        BlinkLogger().log_debug('journal outgoing id=%s -> present in GUI (create_if_needed=%s)'
                                % (msg['message_id'], create_if_needed))
        self._presentJournalOutgoingMessage(account, msg, state, create_if_needed, last_id)

    @objc.python_method
    @run_in_gui_thread
    def _presentJournalOutgoingMessage(self, account, msg, status, create_if_needed, last_id):
        direction = 'outgoing'
        BlinkLogger().log_debug('Sync %s %s message %s with %s' % (msg['direction'], msg['state'], msg['message_id'], msg['contact']))

        sender_identity = ChatIdentity(account.uri, account.display_name)
        remote_identity = SIPURI.parse(str('sip:%s' % msg['contact']))

        viewer = self.getWindow(remote_identity, msg['contact'], account, note_new_message=False, create_if_needed=create_if_needed)
        if viewer is None:
            return

        window = self.windowForViewer(viewer).window()

        viewer.gotMessage(sender_identity, msg['message_id'], msg['message_id'], direction, (msg['content'] or '').encode(), msg['content_type'], is_replication_message=True, window=window, cpim_imdn_events=msg['disposition'], imdn_timestamp=msg['timestamp'], account=account, from_journal=True, status=status, metadata=msg.get('metadata'))

        if (last_id and create_if_needed):
            self.noteViewer_isComposing_(viewer, False)

    def setOwner_(self, owner):
        self._owner = owner

    @objc.python_method
    def raiseLastWindowFront(self):
        try:
            window = self.windows[0]
        except IndexError:
            return False

        window.window().makeKeyAndOrderFront_(None)
        return True

    @objc.python_method
    def useMessagePanel(self):
        """Host conversations in the main window drawer instead of the tabbed
        SMS window. See MessageHost.USE_MESSAGE_PANEL."""
        from MessageHost import USE_MESSAGE_PANEL
        return USE_MESSAGE_PANEL

    @objc.python_method
    def setMessagePanelController(self, controller):
        self._message_panel_controller = controller

    @objc.python_method
    def messagePanelController(self):
        return getattr(self, '_message_panel_controller', None)

    @objc.python_method
    def _findViewer(self, target, instance_id, account):
        # Resolved once for the whole sweep rather than once per viewer: the
        # target does not change while we look, and resolving it means walking
        # every contact in every group.
        target_contact = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI(target)
        # A viewer on this very address wins over one of the same contact that
        # is on another of their addresses.
        same_contact = None
        for window in self.windows:
            for viewer in window.viewers:
                if viewer.matchesTargetOrInstanceAndAccount(target, instance_id, account,
                                                            target_contact):
                    if instance_id is not None or same_address(viewer.target_uri, target):
                        return viewer
                    same_contact = same_contact or viewer
        for viewer, host in list(self.viewer_hosts.items()):
            if host is None or host in self.windows:
                continue
            if not self._hostHasViewer(host, viewer):
                self.viewer_hosts.pop(viewer, None)
                continue
            if viewer.matchesTargetOrInstanceAndAccount(target, instance_id, account,
                                                        target_contact):
                if instance_id is not None or same_address(viewer.target_uri, target):
                    return viewer
                same_contact = same_contact or viewer
        return same_contact

    @objc.python_method
    def viewerForTarget(self, target, display_name, account, create_if_needed=True, instance_id=None, selected_contact=None, is_replication_message=False, defer_contact=False):
        """Find or create the SMSViewController for a conversation.

        Pure model work: never creates, raises or touches a window. Call
        presentViewer() to put the result on screen.

        selected_contact is given by whoever opens a conversation on purpose,
        with the address to use: a viewer of that contact found on another
        address is moved to it. Without it the viewer is returned as it is.
        """
        instance_id = bare_instance_id(instance_id) or None

        # A Bonjour conversation is addressed by instance id. Without one
        # there is nobody to address: no route can be resolved, every
        # message fails, and the viewer cannot be moved to an account that
        # would work. The callers all choose the account properly now, so
        # reaching here means a path that does not -- refuse rather than
        # build the conversation and let it fail message by message.
        if account is BonjourAccount() and not instance_id:
            BlinkLogger().log_error('Refusing a Bonjour conversation with %s: '
                                    'no neighbour instance id' % target)
            return None

        if display_name and display_name.startswith("sip:"):
            display_name = display_name[4:]

        _t = load_trace_tick()
        viewer = self._findViewer(target, instance_id, account)
        load_trace_bucket('-- find viewer', _t)
        if viewer is not None and selected_contact is not None:
            viewer.setTarget(target)
        if viewer is None and create_if_needed:
            viewer = SMSViewController.alloc().initWithAccount_target_name_instance_(account, target, display_name, instance_id, selected_contact, is_replication_message=is_replication_message, defer_contact=defer_contact)
        return viewer

    @objc.python_method
    def _createHostForViewer(self, viewer):
        """Pick the host for a viewer that has none. The single branch point
        between the tabbed window and the drawer."""
        if self.useMessagePanel():
            panel = self.messagePanelController()
            if panel is None:
                # the pane is built lazily on first use; ask the main window
                # for it rather than silently falling back to a window
                owner = getattr(self, '_owner', None)
                if owner is not None and hasattr(owner, 'messagePane'):
                    try:
                        panel = owner.messagePane()
                    except Exception as e:
                        BlinkLogger().log_error('Cannot create the messages pane: %s' % e)
            if panel is not None:
                return panel
        if not self.windows:
            window = SMSWindowController.alloc().initWithOwner_(self)
            self.windows.append(window)
            return window
        return self.windows[0]

    @objc.python_method
    def presentViewer(self, viewer, focus=False, note_new_message=True):
        """Attach a viewer to a host if it has none, then bring it to front."""
        if viewer is None:
            return None

        host = self.windowForViewer(viewer)
        if host is None:
            host = self._createHostForViewer(viewer)
            viewer.windowController = host
            self.viewer_hosts[viewer] = host
            host.addViewer(viewer, focusTab=focus)

        # It is on screen now, so the history it did not replay when its view
        # loaded is due.
        try:
            viewer.replayHistoryIfNeeded()
        except AttributeError:
            pass

        if note_new_message:
            BlinkLogger().log_info("Conversation with %s presented (focus=%s)" % (viewer.target_uri, focus))
            if hasattr(host, 'bringToFront'):
                host.bringToFront(focus)
            elif focus:
                host.window().makeKeyAndOrderFront_(None)
            else:
                host.window().orderFront_(None)
            NSApp.delegate().noteNewMessage(host)

        return host

    @objc.python_method
    def getWindow(self, target, display_name, account, create_if_needed=True, note_new_message=True, focusTab=False, instance_id=None, content=None, content_type=None, selected_contact=None, is_replication_message=False):
        """Back-compat wrapper over viewerForTarget + presentViewer.

        Returns the viewer, as it always has, despite the name.
        """
        viewer = self.viewerForTarget(target, display_name, account, create_if_needed=False, instance_id=instance_id, selected_contact=selected_contact, is_replication_message=is_replication_message)

        if viewer is None and instance_id is None:
            # Nothing matched on (target, account), but the conversation
            # with this person may be open on a DIFFERENT account -- and
            # it is the same conversation: same row, same history, same
            # person. Without this an open conversation silently misses
            # every message that arrives on another of the user's
            # accounts, which is filed and badged behind its back.
            viewer = self.openViewerForURI(target)

        if content_type == IMDNDocument.content_type:
            # IMDN never creates or raises anything; it only moves statuses.
            if not viewer:
                #BlinkLogger().log_error('No viewer found')
                return

            try:
                document = IMDNDocument.parse(content)
            except ParserError as e:
                BlinkLogger().log_error('Failed to parse IMDN payload: %s' % str(e))
            else:
                imdn_message_id = document.message_id.value
                imdn_status = document.notification.status.__str__()

                if imdn_status == 'delivered':
                    viewer.update_message_status(imdn_message_id, MSG_STATE_DELIVERED)
                elif imdn_status == 'displayed':
                    viewer.update_message_status(imdn_message_id, MSG_STATE_DISPLAYED)
                elif imdn_status == 'failed':
                    viewer.update_message_status(imdn_message_id, MSG_STATE_FAILED)

        if viewer is None and create_if_needed:
            viewer = self.viewerForTarget(target, display_name, account, create_if_needed=True, instance_id=instance_id, selected_contact=selected_contact, is_replication_message=is_replication_message)

        if viewer is not None:
            self.presentViewer(viewer, focus=focusTab, note_new_message=note_new_message)

        return viewer

    @objc.python_method
    def dettachSMSViewer(self, viewer):
        oldWindow = self.windowForViewer(viewer)
        oldWindow.removeViewer_(viewer)
        window = SMSWindowController.alloc().initWithOwner_(self)
        self.windows.append(window)
        window.addViewer(viewer)
        self.viewer_hosts[viewer] = window
        window.window().makeKeyAndOrderFront_(None)
        return window

    @objc.python_method
    def windowForViewer(self, viewer):
        """The host currently showing this viewer, or None.

        Named for its history; hostForViewer() is the same thing under the
        name the drawer work uses.
        """
        host = self.viewer_hosts.get(viewer)
        if host is not None and self._hostHasViewer(host, viewer):
            return host

        for window in self.windows:
            if viewer in window.viewers:
                self.viewer_hosts[viewer] = window
                return window

        self.viewer_hosts.pop(viewer, None)
        return None

    @objc.python_method
    def hostForViewer(self, viewer):
        return self.windowForViewer(viewer)

    @objc.python_method
    def _hostHasViewer(self, host, viewer):
        try:
            return viewer in host.viewers
        except Exception:
            return False

    @objc.python_method
    def handle_notification(self, notification):
        # MessageSaved fires once per history insert -- thousands of them
        # during a journal sync. It only touches a dict and the log, so
        # paying a GUI-thread dispatch for each was enough on its own to
        # freeze the app for the length of the sync.
        if notification.name == 'MessageSaved':
            self._NH_MessageSaved(notification.sender, notification.data)
            return
        self._handleNotificationOnGUIThread(notification)

    @objc.python_method
    @run_in_gui_thread
    def _handleNotificationOnGUIThread(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification.sender, notification.data)

    @objc.python_method
    def addressbookAnswered(self, account):
        """Whether the server addressbook, which may carry this account's key,
        has been fetched. Without XCAP there is nothing to wait for. Unlike
        escrowQuestionAnswered there is no timeout: this is what keeps the
        Generate menu item disabled until it is no longer too early."""
        return account.id in self.key_escrow_checked or not account.xcap.enabled

    @objc.python_method
    def escrowQuestionAnswered(self, account):
        """Whether we yet know if the account storage keeps a key for this account.

        Generating a keypair is irreversible in the only way that matters --
        the messages encrypted to the old one stop being readable -- so the
        offer waits until the account storage has answered. The wait is
        bounded: after 15 seconds an unanswered fetch stops being a reason to
        withhold the prompt.
        """
        if self._keyStorageAnswered(account):
            return True
        first_asked = self.generate_prompt_deferred.setdefault(account.id, time.time())
        return time.time() - first_asked > 15

    @objc.python_method
    @run_in_gui_thread
    def escrowPrivateKey(self, account, force=False):
        """Escrow this device's keypair in the account storage.

        The escrow lets another of the user's devices adopt this account's
        existing key instead of generating a fresh one and orphaning every
        message encrypted to the old one. KeyEscrow refuses on its own when
        writing would destroy a key rather than back one up; this only reports
        what it decided.
        """
        if account is None or account is BonjourAccount():
            return

        written, reason = write_escrow(account, force=force)

        alert = NSAlert.alloc().init()
        alert.setMessageText_(NSLocalizedString("PGP Key Escrow", "Window title"))
        if written:
            alert.setInformativeText_(NSLocalizedString("The private key of account %s has been encrypted with the account password and saved on the server. Your other devices can now adopt this key instead of generating their own.", "label") % account.id)
        else:
            alert.setInformativeText_(NSLocalizedString("The key of account %s was not saved. %s", "label") % (account.id, reason or ''))
        alert.addButtonWithTitle_(NSLocalizedString("OK", "button"))
        alert.runModal()

    @objc.python_method
    @run_in_gui_thread
    def showExportPrivateKeyPanel(self, account):
        self.export_key_window = ExportPrivateKeyController(account, self.sendMessage);

    @objc.python_method
    @run_in_gui_thread
    def showGeneratePrivateKeyPanel(self, account):
        # Private keys are never generated silently. Show a confirmation
        # modal first; if a key already exists, warn that it will be
        # overwritten and old encrypted messages will become unreadable.
        if account is None or account is BonjourAccount():
            return False

        if not pgp_messaging_possible(account):
            # PGP needs SylkServer; nothing to offer, and silently: most
            # domains do not run it
            return False

        if not self.escrowQuestionAnswered(account) and account.id not in self.key_storage_wait_over:
            # The account storage has not answered yet, and it may keep this
            # account's real key. Generating one now would mint a second
            # keypair and leave every existing message unreadable, so say
            # nothing; the prompt comes back the next time a viewer opens.
            BlinkLogger().log_info('Waiting for the account storage of %s before offering to generate a '
                                   'PGP key -- it may already keep one' % account.id)
            return False

        keys_path = ApplicationData.get('keys')
        default_path = "%s/%s.privkey" % (keys_path, account.id)
        has_key = (bool(account.sms.private_key) and os.path.exists(account.sms.private_key)) or os.path.exists(default_path)

        server_has_key = self.server_key_state.get(account.id) == 'present'
        alert = NSAlert.alloc().init()
        alert.setMessageText_(NSLocalizedString("Generate PGP Private Key", "Window title"))
        if not has_key and server_has_key:
            alert.setInformativeText_(NSLocalizedString("The server holds a PGP public key for account %s, so another device has a private key for it, but no backup of it is saved on the server. A new key makes the messages encrypted to the other one unreadable here. Better: save the key to the server from the other device, or import it. Generate a new key anyway?", "label") % account.id)
        elif has_key:
            alert.setInformativeText_(NSLocalizedString("A PGP private key already exists for account %s. Generating a new key will permanently overwrite it, and any messages encrypted with the old key will no longer be readable. Do you want to continue?", "label") % account.id)
        else:
            alert.setInformativeText_(NSLocalizedString("Account %s has no PGP private key yet. A key is required to send and receive encrypted messages. Do you want to generate one now?", "label") % account.id)
        alert.addButtonWithTitle_(NSLocalizedString("Generate", "button"))
        alert.addButtonWithTitle_(NSLocalizedString("Cancel", "button"))

        if alert.runModal() != NSAlertFirstButtonReturn:
            BlinkLogger().log_info("PGP key generation cancelled for %s" % account.id)
            if not has_key:
                self.key_generation_declined.add(account.id)    # not asked again in this run
            return False

        # made in a thread: 4096-bit RSA takes seconds, and the key is in place
        # (open conversations reload it) when it is done
        self.key_generation_declined.discard(account.id)
        self.generateKeyInBackground(account)
        return True

    @objc.python_method
    @objc.python_method
    def _log_incoming_message(self, direction, account, sender_identity, recipient,
                              content_type, content, imdn_id, is_cpim,
                              replicated, instance_id):
        """One line per message off the wire, logged before anything decides
        what to do with it.

        Everything past this point either dispatches on the content type or
        drops the message, and a dropped one used to leave no trace at all --
        which is why an unsupported type, or a payload filed under the wrong
        contact, could only be found by guessing. This is the raw facts in
        the order they matter: who, to whom, what, and how much of it.
        """
        try:
            size = len(content) if content is not None else 0
        except TypeError:
            size = 0

        head = ''
        try:
            if isinstance(content, bytes):
                head = content[:64].decode('utf-8', 'replace')
            elif isinstance(content, str):
                head = content[:64]
        except Exception:
            head = ''

        try:
            origin = format_identity_to_string(sender_identity)
        except Exception:
            origin = str(sender_identity)

        parts = ['direction=%s' % direction,
                 'from=%s' % origin,
                 'to=%s' % recipient,
                 'account=%s' % (account.id if account is not None else 'none'),
                 'type=%s' % (content_type or 'none'),
                 'size=%d' % size,
                 'id=%s' % (imdn_id or '-')]
        if is_cpim:
            parts.append('cpim')
        if replicated:
            parts.append('replicated')
        if 'BEGIN PGP MESSAGE' in head:
            parts.append('encrypted')
        if instance_id:
            parts.append('instance=%s' % instance_id)

        BlinkLogger().log_info('Message received: %s' % ' '.join(parts))


    @objc.python_method
    def _dump_file_transfer_payload(self, content, metadata=None):
        """The whole envelope of a file transfer that arrived LIVE.

        Only the live path, deliberately. A journalled copy has already
        been through the server's store and replay, so it cannot answer
        the question this exists for: whether a field the sender says it
        sent -- a recording's peaks, its spectrum, its duration -- was on
        the wire in the first place, or was lost somewhere after. Dumping
        the replayed copy too would just produce two versions of the same
        ambiguity.

        Logged whole rather than summarised: a summary can only report
        the fields somebody thought to look for, and the point of this is
        the field nobody expected to be missing.
        """
        try:
            body = content.decode('utf-8', 'replace') if isinstance(content, bytes) else content
        except Exception as e:
            BlinkLogger().log_error('Cannot read the file transfer payload: %s' % e)
            return
        if not isinstance(body, str):
            return

        BlinkLogger().log_info('File transfer payload (live, %d bytes):' % len(body))
        try:
            envelope = json.loads(body)
        except (TypeError, ValueError):
            # Not JSON: an RCS XML transfer, or an encrypted body. Say so
            # and print it -- unreadable here is itself the answer.
            BlinkLogger().log_info('  not JSON: %s' % body[:800])
        else:
            if isinstance(envelope, dict):
                BlinkLogger().log_info('  keys: %s' % ','.join(sorted(envelope)))
                for key in sorted(envelope):
                    BlinkLogger().log_info('  %s = %s'
                                           % (key, _describe_payload_value(envelope[key])))
            else:
                BlinkLogger().log_info('  %s' % body[:800])

        if metadata:
            # The CPIM side-band. Location v2 travels here; if a recording
            # ever ships its peaks this way instead of in the body, this is
            # where they would show up -- and Blink drops it for file
            # transfers, which would be the bug.
            text = metadata if isinstance(metadata, str) else str(metadata)
            BlinkLogger().log_info('  CPIM Metadata side-band (%d bytes): %s'
                                   % (len(text), text[:600]))

    @objc.python_method
    def _seenKey(self, key, account=None):
        """The ring's key for an id: per account when the account is known.

        A message between two accounts of this device has one Message-ID
        for both copies, the one sent and the one received; keyed on the
        id alone, the second copy looked like a repeat of the first and
        was dropped from the other account's history.
        """
        account_id = getattr(account, 'id', None) if account is not None else None
        return '%s/%s' % (account_id, key) if account_id else str(key)

    @objc.python_method
    def _seenMessage(self, key, account=None):
        """Whether this id has been taken in before. Records it if not.

        One ring for both kinds of id: they are drawn from different
        headers but they answer the same question, and a message whose
        Call-Id is new while its Message-ID is not is still the message
        the user has already read.
        """
        if not key:
            return False
        key = self._seenKey(key, account)
        seen = self.seen_message_ids
        if key in seen:
            seen.move_to_end(key)
            return True
        seen[key] = True
        while len(seen) > self.MAX_SEEN_MESSAGE_IDS:
            seen.popitem(last=False)
        return False

    def _NH_SIPEngineGotMessage(self, sender, data):
        is_cpim = False
        cpim_message = None
        imdn_id = str(uuid.uuid4())
        imdn_timestamp = None
        cpim_imdn_events = None
        # The generic per-message side-band: a CPIM *body* header named
        # Metadata in the urn:ag-projects:xml:ns:cpim namespace (prefix
        # agp). Location sharing is its first user — from payload version
        # 2 on, the cleartext lifecycle envelope travels here and the
        # body is nothing but the encrypted coordinates.
        metadata = None
    
        call_id = data.headers.get('Call-ID', Null).body
        is_replication_message = data.headers.get('X-Replicated-Message', Null).body
        # Bare, at the door. Everything downstream keys on it -- the
        # history row, the transfer cache folder, the contact row, the
        # unread badge -- and the URN form reached some of them and not
        # others, which showed up as a second Bonjour contact named
        # urn:uuid:<the id of a neighbour already in the list>.
        instance_id = bare_instance_id(
            data.from_header.uri.parameters.get('instance_id', None)) or None
        # The transport's own repeat: same request, same Call-Id, sent
        # again because our answer did not get back in time.
        if self._seenMessage(call_id):
            BlinkLogger().log_info('Dropped a repeat of the message with Call-Id %s' % call_id)
            return
            
        direction = 'incoming'

        try:
            data.request_uri.parameters['instance_id']
        except KeyError:
            if is_replication_message:
                account = AccountManager().find_account(data.from_header.uri)

                if account and not account.enabled:
                    account = None

                if not account:
                    direction = 'incoming'
                    account = AccountManager().find_account(data.to_header.uri)
                    if account and not account.enabled:
                        account = None
                else:
                    direction = 'outgoing'

                if not account:
                    BlinkLogger().log_warning("Could not find local enabled account for message from %s to %s" % (data.from_header.uri, data.to_header.uri))
                    return
            else:
                account = AccountManager().find_account(data.to_header.uri)
        else:
            account = BonjourAccount()

        imdn_id = None
        if data.content_type == 'message/cpim':
            is_cpim = True

            try:
                cpim_message = CPIMPayload.decode(data.body)
            except CPIMParserError:
                BlinkLogger().log_warning("Incoming message from %s has invalid CPIM content" % format_identity_to_string(data.from_header))
                return
            else:
                content = cpim_message.content
                content_type = cpim_message.content_type
                imdn_timestamp = cpim_message.timestamp

                for h in cpim_message.additional_headers:
                    if h.name == "Message-ID":
                        imdn_id = h.value
                    if h.name == "Disposition-Notification":
                        cpim_imdn_events = h.value
                    if h.name == "Metadata":
                        metadata = h.value
                
                sender_identity = cpim_message.sender or data.from_header
                if direction == 'outgoing':
                    window_tab_identity = cpim_message.recipients[0] if cpim_message.recipients else data.to_header
                else:
                    window_tab_identity = sender_identity

        else:
            content = data.body
            content_type = data.content_type
            sender_identity = data.from_header
            window_tab_identity = data.to_header if direction == 'outgoing' else sender_identity

        # A note about a call recording: it says which conversation the
        # recording belongs in, and places it.
        if content_type == LEGACY_LOCATION_CONTENT_TYPE and account is not None:
            try:
                self.noteCallRecording(account, content)
            except Exception as e:
                BlinkLogger().log_error('Cannot read a call recording note: %s' % e)

        # And the recording itself, which is uploaded from an account to
        # itself -- the server takes an upload from nobody else -- so
        # filed by its addresses it would open a conversation with
        # ourselves.
        if content_type in FILE_TRANSFER_CONTENT_TYPES:
            party = None
            try:
                envelope = file_transfer_envelope(content) or {}
                transfer_id = str(envelope.get('transfer_id') or '')
                # The Sylk JSON envelope names the transfer; the GSMA RCS
                # FT-HTTP XML the server broadcasts does not, and that is
                # the spelling our own upload comes back in. Its CPIM
                # Message-ID is the transfer id -- the server reuses ours
                # -- so the id of the message is the fallback, and it is
                # the ONLY thing that identifies the echo of a recording.
                # Without it the echo was taken in whole: a second bubble
                # in a conversation with ourselves, that conversation
                # pushed to the top of the list, and a row for the note to
                # go and delete a moment later.
                candidates = set(x for x in (transfer_id, str(imdn_id or ''),
                                             str(call_id or '')) if x)
                echo = candidates & self.ownSelfTransfers
                if echo:
                    transfer_id = sorted(echo)[0]
                    # Our own upload, come back to us. This device already
                    # has the row, the file and the bubble, in the right
                    # conversation. Taken in again it is a notification
                    # about a recording we just made ourselves and a
                    # conversation with ourselves shoved to the top of the
                    # list -- and the row it would write is the one the
                    # note then has to go and delete. Swallowed here, at
                    # the door, which is the only place it costs nothing.
                    BlinkLogger().log_info('Swallowed the echo of our own transfer %s'
                                           % transfer_id)
                    return
                # The same fallback, for the same reason, on the device
                # that did NOT make the recording: the note names a
                # transfer id, and the XML the transfer arrives in does
                # not repeat it anywhere but the message id.
                for candidate in (transfer_id, str(imdn_id or ''), str(call_id or '')):
                    party = candidate and self.callRecordingParties.get(candidate)
                    if party:
                        break
            except Exception as e:
                BlinkLogger().log_error('Cannot place a recording: %s' % e)
            if party:
                BlinkLogger().log_info('Transfer belongs to the conversation with %s, '
                                       'not %s' % (party,
                                                   format_identity_to_string(window_tab_identity)))
                window_tab_identity = ChatIdentity(
                    SIPURI.parse(str('sip:%s' % party)), '')

        # Every message needs an id that a second copy of it would share.
        # A CPIM body with no Message-ID header left this as None, and None
        # is not an identity: two copies of such a message looked like two
        # different messages to every check downstream, the renderer's
        # included. The Call-Id is the next best thing -- it is at least
        # this message's own.
        if is_cpim and not imdn_id:
            imdn_id = call_id

        # The sender's own repeat: a new transaction carrying a message we
        # have already taken in, sent because our receipt never got back.
        # Only the CPIM Message-ID can tell us that -- it is the one id the
        # two copies share, the Call-Id having changed with the transaction.
        #
        # Is-composing is exempt. It is a state rather than a message, and a
        # sender that reuses one id for the whole time it is typing would go
        # quiet after the first indication. IMDN receipts are exempt for the
        # opposite reason: a client is free to send its receipt under the id
        # of the message it is reporting on, and dropping one as a repeat of
        # that message would cost a delivered or read mark for ever. Acting
        # on the same receipt twice costs nothing -- it sets a status that
        # is already set.
        if (is_cpim and imdn_id and imdn_id != call_id
                and content_type not in (IsComposingDocument.content_type,
                                         IMDNDocument.content_type)
                and self._seenMessage(imdn_id, account)):
            BlinkLogger().log_info('Dropped a second copy of message %s from %s'
                                   % (imdn_id, format_identity_to_string(sender_identity)))
            return

        # Our own conversation-read marker, fanned back to us by the server.
        # This device already cleared the badge and sent the receipts;
        # applying it again is a redundant write at best, and at worst
        # clears a message that landed between the send and the echo.
        if (content_type == 'application/sylk-conversation-read'
                and account is not None and account is not BonjourAccount()
                and self._isEchoOfOwnConversationRead(content)):
            return

        uri = format_identity_to_string(window_tab_identity)
        self._log_incoming_message(direction, account, sender_identity, uri,
                                   content_type, content, imdn_id, is_cpim,
                                   is_replication_message, instance_id)

        # A request meant for the server, seen in passing. It is not a
        # message: it renders as nothing, stores as nothing, and warning
        # about it would put a line in the log for every key lookup anyone
        # makes. The line above already recorded that it arrived.
        if content_type in SERVER_API_REQUEST_CONTENT_TYPES:
            return

        # Account storage changed (contact avatars, the key escrow). Sent by the
        # server from the account to itself and never journalled: not a message,
        # never shown, notified or counted as unread. docs/CONTACT-AVATARS.md
        if content_type == STORAGE_CHANGED_CONTENT_TYPE:
            if account is not None and account is not BonjourAccount():
                try:
                    AccountStorage().handle_changed(account, content)
                except Exception as e:
                    BlinkLogger().log_error('[avatar] Cannot apply a storage change: %s' % e)
                try:
                    from KeyStorage import KeyStorage
                    KeyStorage().handle_changed(account, content)
                except Exception as e:
                    BlinkLogger().log_error('[pgp] Cannot apply a storage change: %s' % e)
            return

        if content_type == MESSAGES_BULK_DELETE_CONTENT_TYPE:
            # The journal brings it again; the second run erases nothing more.
            self.applyMessagesBulkDelete(account, content, 'live')
            return

        # Live only: a replicated copy has already been through the
        # server's store and replay, so it cannot say what was on the wire.
        if content_type in FILE_TRANSFER_CONTENT_TYPES and not is_replication_message:
            self._dump_file_transfer_payload(content, metadata)
        
        if content_type == 'text/pgp-public-key' and not is_replication_message and account is not None and account is not BonjourAccount():
            sender_aor = '%s@%s' % (data.from_header.uri.user.decode() if isinstance(data.from_header.uri.user, bytes) else data.from_header.uri.user,
                                    data.from_header.uri.host.decode() if isinstance(data.from_header.uri.host, bytes) else data.from_header.uri.host)
            if sender_aor.lower() == str(account.id).lower():
                # the server's answer to our own key lookup
                text = content.decode() if isinstance(content, bytes) else content
                BlinkLogger().log_info('[pgp] %s: the server sent our own public key' % account.id)
                self.serverPublicKeyReceived(account, text)

        if content_type == 'text/pgp-public-key':
            BlinkLogger().log_info('Public key message received from %s for %s (%s)'
                                   % (format_identity_to_string(sender_identity),
                                      uri, 'our own, replicated' if direction == 'outgoing'
                                      else 'incoming'))
            # An outgoing key is OUR key, replicated back to us because we
            # sent it from another device. `uri` here is the recipient, so
            # importing it would file our own key under their address and
            # destroy the key we actually hold for them. There is nothing to
            # import either way: we already have our own key.
            if direction == 'outgoing':
                BlinkLogger().log_info('Our own public key was replicated to %s, nothing to import' % uri)
                return

            #BlinkLogger().log_info(u"Public key of %s received" % (format_identity_to_string(sender_identity)))
            # Public-key exchange is a control message — never raise a window.
            viewer = self.getWindow(SIPURI.new(window_tab_identity.uri), window_tab_identity.display_name, account, instance_id=instance_id, create_if_needed=False, note_new_message=False, content=content, content_type=content_type)
           
            try:
                acc = AccountManager().get_account(uri);
            except KeyError:
                pass
            else:
                if acc.sms.private_key:
                    BlinkLogger().log_info(u"Public key save skipped for accounts that have private keys")
                    return

            public_key = ''
            start_public = False

            for l in content.decode().split("\n"):
                if l == "-----BEGIN PGP PUBLIC KEY BLOCK-----":
                    start_public = True

                if l == "-----END PGP PUBLIC KEY BLOCK-----":
                    public_key = public_key + l + '\n'
                    start_public = False
                    break

                if start_public:
                    public_key = public_key + l + '\n'
            
            if public_key:
                self._warn_if_key_mismatched(public_key, uri)
                public_key_checksum = hashlib.sha1(public_key.encode()).hexdigest()
                key_file = "%s/%s.pubkey" % (self.keys_path, uri)
                fd = open(key_file, "wb+")
                fd.write(public_key.encode())
                fd.close()
                nc_title = NSLocalizedString("Public key", "System notification title")
                nc_subtitle = format_identity_to_string(sender_identity, check_contact=True, format='full')
                nc_body = NSLocalizedString("Public key received", "System notification title")
                #NSApp.delegate().gui_notify(nc_title, nc_body, nc_subtitle)
                self.notification_center.post_notification('PGPPublicKeyReceived', sender=account, data=NotificationData(uri=uri, key=public_key))
                
                self.saveContact(uri, {'public_key': key_file, 'public_key_checksum': public_key_checksum})
                #BlinkLogger().log_info(u"Public key for %s saved to %s" % (uri, key_file))
            else:
                 BlinkLogger().log_info(u"No public PGP key detected in the payload")
            return

        elif content_type == 'application/sylk-contact-update':
            # Retired: accepted and ignored, so a device still running the old
            # build is not answered with an error. See the addressbook-update
            # spec, section 10.
            return
        elif content_type == CALL_CONTENT_TYPE:
            self.handleCallRecord(account, content, data.from_header.uri)
            return
        elif content_type == AddressbookNotify.CONTENT_TYPE:
            self.handleAddressbookNotify(account, content, data.from_header.uri)
            return
        elif content_type == DATA_EXPORT_CONTENT_TYPE:
            # Another device of ours is exporting its history. Memory only:
            # never stored, never rendered.
            self.handleDataExportAnnouncement(account, content, data.from_header.uri)
            return
        elif content_type == 'text/pgp-private-key':
            BlinkLogger().log_info('PGP private key from %s to %s received' % (data.from_header.uri, account.id))

            if account.id == str(data.from_header.uri).split(":")[1]:
                public_key = ''
                private_key_encrypted = ''

                start_public = False
                start_private = False

                for l in content.decode().split("\n"):
                    if l == "-----BEGIN PGP PUBLIC KEY BLOCK-----":
                        start_public = True

                    if l == "-----BEGIN PGP MESSAGE-----":
                        start_public = False
                        start_private = True

                    if start_public:
                        public_key = public_key + l + "\n"

                    if start_private:
                        private_key_encrypted = private_key_encrypted + l + "\n"

                public_key_path = "%s/%s.pubkey" % (self.keys_path, account.id)

                try:
                    _public_key = open(public_key_path, 'rb').read()
                except Exception as e:
                    BlinkLogger().log_info('Cannot import my own PGP public key: %s' % str(e))
                else:
                    if _public_key.decode().strip() == public_key.strip():
                        BlinkLogger().log_info('PGP keys are the same')
                        nc_title = NSLocalizedString("Private key", "System notification title")
                        nc_subtitle = format_identity_to_string(account, format='full')
                        nc_body = NSLocalizedString("Private key is the same", "System notification title")
                        NSApp.delegate().gui_notify(nc_title, nc_body, nc_subtitle)
                        return
                    else:
                        BlinkLogger().log_info('PGP keys differ')

                if not private_key_encrypted:
                    self.log_info('PGP private key not found')
                    return

                self.import_key_window = ImportPrivateKeyController(account, public_key, private_key_encrypted);
            return
        elif content_type == 'application/sylk-api-token':
            BlinkLogger().log_info('Sylk history token for %s received' % account.id)
            try:
                data = json.loads(content)
            except (TypeError, json.decoder.JSONDecodeError):
                pass
            else:
                try:
                    token = data['token']
                    url = data['url']
                except KeyError:
                    BlinkLogger().log_info('Failed to parse history url payload %s' % data)
                else:
                    account.sms.history_token = token
                    account.sms.history_url = url
                    account.save()
                    self.syncConversations(account)
                    BlinkLogger().log_info('Saved history url %s' % url)

            return
        elif content_type == IsComposingDocument.content_type:
            if direction == 'outgoing':
                # Our own typing state, replicated back by the server (from
                # this device or another of ours). window_tab_identity is the
                # PEER for an outgoing copy, so without this we announce that
                # they are typing whenever we are.
                return
            content = cpim_message.content if is_cpim else data.body
            try:
                msg = IsComposingMessage.parse(content)
            except ParserError as e:
                BlinkLogger().log_error('Failed to parse Is-Composing payload: %s' % str(e))
            else:
                state = msg.state.value
                refresh = msg.refresh.value if msg.refresh is not None else None
                content_type = msg.content_type.value if msg.content_type is not None else None
                last_active = msg.last_active.value if msg.last_active is not None else None

                # The rows first and unconditionally. A conversation being
                # open is a fact about this application, not about the
                # person typing, and the indicator must not depend on one
                # -- an unopened conversation is exactly where it earns
                # its keep. Discarding an indication that is older than
                # the refresh it asks for is the one thing checked first,
                # the same rule the viewer applies to its own header.
                stale = (state == 'active' and last_active is not None
                         and last_active - ISOTimestamp.now() > datetime.timedelta(seconds=refresh or 120))
                if not stale:
                    # Under the key this conversation is filed by, which
                    # for a neighbour is their instance id: the contact
                    # row asks by the key it carries, and a Bonjour row
                    # carries the id. Keyed by the address, the state was
                    # stored under something nothing reads -- and the
                    # address the indication arrives on is not even the
                    # one the row holds, since the row keeps a port and
                    # transport the wire aor does not.
                    self.noteComposingIndication(
                        instance_id if (account is BonjourAccount() and instance_id)
                        else format_identity_to_string(window_tab_identity, format='aor'),
                        state == 'active', refresh)

                viewer = self.getWindow(SIPURI.new(window_tab_identity.uri), window_tab_identity.display_name, account, create_if_needed=False, note_new_message=False, instance_id=instance_id)

                if viewer:
                    viewer.gotIsComposing(self.windowForViewer(viewer), state, refresh, last_active)
            return
        elif content_type == IMDNDocument.content_type:
            # Delivery/display receipts must update message state silently —
            # they must never create or raise a window.
            viewer = self.getWindow(SIPURI.new(window_tab_identity.uri), window_tab_identity.display_name, account, instance_id=instance_id, create_if_needed=False, note_new_message=False, content=content, content_type=content_type)
            return

        elif content_type == 'application/sylk-conversation-read':
            self.applyConversationRead(account, content)
            return

        elif content_type == 'application/sylk-conversation-remove':
            # It also read `msg['content']` here, and `msg` is the
            # is-composing document parsed in the branch above -- bound only
            # when one has arrived, and never a dict. Every live conversation
            # removal has therefore ended in an exception rather than in a
            # removal. The address is in `content`, in either of the two
            # shapes the journal and this client use.
            self.applyConversationRemoval(account, content, before_time=imdn_timestamp)
            return

        elif content_type not in ('text/plain', 'text/html', 'application/sylk-message-remove',
                                  LOCATION_CONTENT_TYPE, LEGACY_LOCATION_CONTENT_TYPE
                                  ) + FILE_TRANSFER_CONTENT_TYPES:
            # Nothing here renders this, so it is stored rather than
            # dropped. The live copy and the journalled one are the same
            # message; refusing the live one only means waiting for a
            # catch-up to bring it back, and if the catch-up has already
            # passed this point it never will.
            BlinkLogger().log_warning('Message type %s is not supported; storing it unread'
                                      % content_type)
            try:
                self._persistUnsupportedLiveMessage(
                    account, format_identity_to_string(window_tab_identity, format='aor'),
                    imdn_id, call_id, direction, content, content_type,
                    imdn_timestamp or ISOTimestamp.now())
            except Exception as e:
                BlinkLogger().log_error('Cannot store %s message %s: %s'
                                        % (content_type, imdn_id, e))
            return

        # SylkServer's plain text notice of a file transfer, sent for clients
        # that cannot show one: the transfer itself arrives as its own message,
        # so the notice raises no window, no banner and no row.
        if is_file_transfer_notice(content_type, content):
            BlinkLogger().log_debug('Dropped file transfer notice %s: the transfer comes as its own message' % imdn_id)
            return

        # application/sylk-message-metadata is deliberately absent. It is
        # the companion pipeline -- waveforms, reply links, consumed
        # marks, the note placing a call recording -- and not one of its
        # flavours is a message: none may raise a banner, and none may
        # count as unread. It used to carry locations as well, which is
        # how a note about the user's own recording reached them as a
        # notification reading "Location".
        note_new_message = content_type in ('text/plain', 'text/html',
                                            LOCATION_CONTENT_TYPE
                                            ) + FILE_TRANSFER_CONTENT_TYPES and direction == 'incoming'
        # Only genuine incoming chat text (text/* — text/plain, text/html)
        # may raise the window to the front. Location payloads (coordinate
        # ticks and lifecycle signals alike) and every control/sync
        # message must update silently: they must never pop the window or
        # steal focus.
        # Messages sent by myself (any of my own accounts, e.g. from another
        # device) must not raise the window.
        sender_uri = format_identity_to_string(sender_identity)
        is_myself = sender_uri == str(account.id) or AccountManager().has_account(sender_uri)
        raise_window = content_type.startswith('text/') and direction == 'incoming' and not is_myself
        # A live share emits one origin tick followed by many map-update
        # ticks and, at the end, a coordinate-free teardown signal. Only
        # the origin opens a bubble, so only the origin may bump the
        # unread counter.
        if (note_new_message
                and content_type == LOCATION_CONTENT_TYPE
                and self._is_silent_location_tick(str(account.id), content, metadata, content_type)):
            note_new_message = False
        # A share the other side is running is a fact about their address,
        # exactly like a typing state, so it is noted here rather than in
        # the viewer: the contact row has to show it whether or not the
        # conversation is open. Falls back to the cleartext classification
        # when the coordinates cannot be decrypted -- the row is saying
        # that a share is running, which the v2 envelope states in the
        # clear even when its `value` is a blob we have no key for.
        if direction == 'incoming' and content_type == LOCATION_CONTENT_TYPE:
            payload = (self._decode_location_payload(str(account.id), content, metadata, content_type)
                       or envelope_summary(content, metadata, content_type))
            self.noteLocationSharingIndication(
                format_identity_to_string(window_tab_identity, format='aor'), payload)

        # NOTHING arriving over the wire creates a conversation. An open
        # conversation still receives the message live; otherwise the message
        # is written straight to history, the contact's unread count goes up
        # and a notification is posted. The user opens the contact to read it.
        viewer = self.getWindow(SIPURI.new(window_tab_identity.uri), window_tab_identity.display_name, account, note_new_message=raise_window, create_if_needed=False, instance_id=instance_id)

        if content_type == 'application/sylk-message-remove':
            # The removal notice carries no id of its own (the wire log
            # shows it as id=-); the id that matters is the TARGET's, and
            # it is in the payload. Logged here so the line that says a
            # removal arrived can be tied to the one HistoryManager
            # writes saying how many rows it took out.
            try:
                json_data = json.loads(content.decode())
                msg_id = json_data['message_id']
            except (json.decoder.JSONDecodeError, TypeError, KeyError) as e:
                BlinkLogger().log_error('Error parsing message remove %s: %s' % (content.decode(), str(e)))
            else:
                contact = format_identity_to_string(window_tab_identity, format='aor')
                BlinkLogger().log_info('Remove message %s from %s' % (msg_id, contact))
                # Through applyMessageRemoval, exactly as a journalled
                # removal goes: one road, so a live notice and a replayed
                # one cannot disagree about what removal means.
                #
                # The viewer is handed over rather than looked up again:
                # applyMessageRemoval finds one by matching the contact
                # address, and a Bonjour conversation is addressed by
                # instance id -- the address it happens to be answering on
                # is not what it is filed under. getWindow above already
                # found it, by the right key.
                self.applyMessageRemoval(account, msg_id, contact, viewer=viewer)

            return

        if viewer is None:
            # No conversation open for this contact: persist and notify.
            #
            # The instance id for a Bonjour neighbour, not the address they
            # happen to be answering on. Every other path files their
            # conversation under the instance id -- an open viewer does it
            # in add_to_history, the transfer cache does it, the contact row
            # looks up its unread badge by it -- and this one did not, so a
            # message that arrived while the conversation was closed went
            # into history under an address that is different next session,
            # and its unread count was counted against a key nothing reads.
            remote_uri = (instance_id if (account is BonjourAccount() and instance_id)
                          else format_identity_to_string(window_tab_identity, format='aor'))
            try:
                stored = self._persistLiveMessage(
                    account, remote_uri, imdn_id, call_id, direction,
                    content, content_type, imdn_timestamp or ISOTimestamp.now(),
                    metadata=metadata, unread=note_new_message)
            except Exception as e:
                BlinkLogger().log_error('Cannot store live message %s from %s: %s'
                                        % (imdn_id, remote_uri, e))
                return

            if stored and note_new_message:
                # A live message with no conversation open has the same
                # problem replicated ones did: nothing else files the sender
                # under Messages, so an unread badge would have no row to sit
                # on.
                #
                # Through fileConversationContact rather than straight at
                # the group, because that is where the rule about Bonjour
                # lives: a neighbour is keyed by instance id, and handing a
                # UUID to ensureMessagesGroupContains would create an
                # address book contact named after it and sync it to XCAP.
                self.fileConversationContact(remote_uri, account)
                count = self.noteUnreadMessage(remote_uri)
                BlinkLogger().log_info('Message %s from %s stored, %d unread'
                                       % (content_type, remote_uri, count))
                # The sender is the title, the message is the body: macOS
                # already puts "Blink" above both, so a title of "New
                # message" spends the most prominent line saying what the
                # banner obviously is.
                nc_body = self._notificationBody(content, content_type)
                if nc_body is not None:
                    name, icon = self.notificationIdentity(
                        remote_uri, window_tab_identity.display_name)
                    NSApp.delegate().notify_new_message(
                        name, nc_body, None, uri=remote_uri, icon=icon,
                        timestamp=imdn_timestamp)
            return

        # The conversation continues over whichever account the two of
        # them are actually using. Done before the message is handed over
        # so the transcript's note about the move sits above it rather
        # than under the message that caused it.
        peer_uri = (None if account is BonjourAccount()
                    else format_identity_to_string(window_tab_identity, format='aor'))
        if peer_uri is not None and not self.isAddressOfViewersContact(viewer, peer_uri):
            peer_uri = None             # filed with the conversation it was matched to
        self.noteMessageAccount(account, peer_uri or viewer.remote_uri)
        self.adoptAccount(viewer, account)
        # note_new_message: a real incoming message, not a silent update
        if note_new_message:
            self.adoptTarget(viewer, peer_uri)

        if note_new_message:
            self.windowForViewer(viewer).noteNewMessageForSession_(viewer)
        status = MSG_STATE_DELIVERED if direction == 'incoming' else MSG_STATE_SENT

        window = self.windowForViewer(viewer).window()
        viewer.gotMessage(sender_identity, imdn_id, call_id, direction, content, content_type, is_replication_message=is_replication_message, window=window, cpim_imdn_events=cpim_imdn_events, imdn_timestamp=imdn_timestamp, account=account, status=status, metadata=metadata, counts_as_unread=note_new_message, peer_uri=peer_uri)
        
        self.noteViewer_isComposing_(viewer, False)


class ImportPrivateKeyController(NSObject):
    window = objc.IBOutlet()
    pincode = objc.IBOutlet()
    status = objc.IBOutlet()
    importButton = objc.IBOutlet()
    publicKey = None
    privateKey = None
    dealloc_timer = None

    def __new__(cls, *args, **kwargs):
        return cls.alloc().init()

    def __init__(self, account, public_key, private_key_encrypted):
        NSBundle.loadNibNamed_owner_("ImportPrivateKeyWindow", self)
        self.keys_path = ApplicationData.get('keys')
        makedirs(self.keys_path)

        self.account = account;
        self.private_key_encrypted = private_key_encrypted
        self.public_key = public_key
        self.importButton.setEnabled_(False)
        self.window.makeFirstResponder_(self.pincode)
        self.status.setTextColor_(NSColor.blackColor())
        self.status.setStringValue_(NSLocalizedString("Enter pincode to decrypt the key", "status label"));
        self.window.makeKeyAndOrderFront_(None)

    @objc.python_method
    def update(self, account, public_key, private_key_encrypted):
        self.account = account
        self.public_key = public_key
        self.private_key_encrypted = private_key_encrypted
        self.importButton.setEnabled_(False)
        self.window.makeFirstResponder_(self.pincode)

    @objc.IBAction
    def importButtonClicked_(self, sender):
        pincode = str(self.pincode.stringValue()).strip()
        BlinkLogger().log_info("Importing private key...")

        try:
            pgpMessage = pgpy.PGPMessage.from_blob(self.private_key_encrypted.encode())
            decryptedKeyPair = pgpMessage.decrypt(pincode)
            private_key = decryptedKeyPair.message

            BlinkLogger().log_info("Private decrypted")

            self.importButton.setEnabled_(False)
            BlinkLogger().log_info("Key imported sucessfully")
            
            # Same installer the escrow restore uses, so both write the same
            # files and set the same settings -- and so a key being replaced
            # here is archived rather than overwritten.
            install_keypair(self.account, private_key, self.public_key)
            try:
                record_key_provenance(self.account, 'imported')
            except Exception as e:
                BlinkLogger().log_error('[pgp] Cannot record where the key of %s came from: %s' % (self.account.id, e))

            if self.dealloc_timer is None:
                self.dealloc_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(6.0, self, "deallocTimer:", None, True)
                NSRunLoop.currentRunLoop().addTimer_forMode_(self.dealloc_timer, NSRunLoopCommonModes)
                NSRunLoop.currentRunLoop().addTimer_forMode_(self.dealloc_timer, NSEventTrackingRunLoopMode)

#        except (pgpy.errors.PGPDecryptionError, pgpy.errors.PGPError) as e:
        except Exception as e:
            BlinkLogger().log_error("Import private key failed: %s" % str(e))
            self.status.setStringValue_(NSLocalizedString("Key import failed: %s", "status label") % str(e));
            self.status.setTextColor_(NSColor.redColor())
            import traceback
            traceback.print_exc()
        else:
            self.status.setTextColor_(NSColor.greenColor())
            self.status.setStringValue_(NSLocalizedString("Key imported sucessfully", "status label"));
            # the escrow in the account storage follows the imported key (may ask)
            try:
                SMSWindowManager().keyImported(self.account)
            except Exception as e:
                BlinkLogger().log_error('Key escrow of the imported key of %s failed: %s' % (self.account.id, e))

    def deallocTimer_(self, timer):
        self.dealloc_timer.invalidate()
        self.dealloc_timer = None
        self.close()

    def controlTextDidChange_(self, notification):
        pincode = str(self.pincode.stringValue()).strip()
        self.importButton.setEnabled_(len(pincode)==6)

    @objc.IBAction
    def cancelButtonClicked_(self, sender):
        self.close()

    def windowWillClose_(self, notification):
        pass

    def close(self):
        self.window.close()

    def dealloc(self):
        #print('Dealloc ImportPrivateKeyController')
        objc.super(ImportPrivateKeyController, self).dealloc()


class ExportPrivateKeyController(NSObject):
    window = objc.IBOutlet()
    pincode = objc.IBOutlet()
    status = objc.IBOutlet()
    exportButton = objc.IBOutlet()

    def __new__(cls, *args, **kwargs):
        return cls.alloc().init()

    def __init__(self, account, sendMessageFunc):
        NSBundle.loadNibNamed_owner_("ExportPrivateKeyWindow", self)
        self.keys_path = ApplicationData.get('keys')
        makedirs(self.keys_path)

        self.account = account;
        self.sendMessage = sendMessageFunc
        self.passcode = ''.join([str(random.randint(0, 999)).zfill(3) for _ in range(2)])
        self.pincode.setStringValue_(self.passcode);
        self.status.setStringValue_(self.account.id);
        self.window.makeKeyAndOrderFront_(None)

    @objc.IBAction
    def exportButtonClicked_(self, sender):
        #BlinkLogger().log_info("Exporting private key...")

        try:
            self.exportButton.setEnabled_(False)
            private_key_path = "%s/%s.privkey" % (self.keys_path, self.account.id)
            private_key = open(private_key_path, 'rb').read()
            public_key_path = "%s/%s.pubkey" % (self.keys_path, self.account.id)
            public_key = open(public_key_path, 'rb').read()

            pgpMessage = pgpy.PGPMessage.new(private_key)
            enc_message = pgpMessage.encrypt(self.passcode)
            message = public_key.decode() + str(enc_message)

            self.sendMessage(self.account, message, 'text/pgp-private-key')

        except Exception as e:
            BlinkLogger().log_error("Export private key failed: %s" % str(e))
            self.status.setStringValue_(NSLocalizedString("Export failed: %s", "status label") % str(e));
            self.status.setTextColor_(NSColor.redColor())
            import traceback
            traceback.print_exc()
        else:
            self.status.setTextColor_(NSColor.blueColor())
            self.status.setStringValue_(NSLocalizedString("Key Exported sucessfully", "status label"));
            BlinkLogger().log_info("Key exported sucessfully")

    @objc.IBAction
    def cancelButtonClicked_(self, sender):
        self.close()

    def close(self):
        self.window.close()

    def windowWillClose_(self, notification):
        pass

    def dealloc(self):
        print('Dealloc ExportPrivateKeyController')
        objc.super(ExportPrivateKeyController, self).dealloc()
