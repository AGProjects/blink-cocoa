# Copyright (C) 2009-2026 AG Projects. See LICENSE for details.
#

__all__ = ['BlinkContact',
           'BlinkConferenceContact',
           'BlinkPendingWatcher',
           'BlinkPresenceContact',
           'BlinkBlockedPresenceContact',
           'HistoryBlinkContact',
           'BonjourBlinkContact',
           'SearchResultContact',
           'LdapSearchResultContact',
           'SystemAddressBookBlinkContact',
           'BlinkGroup',
           'BonjourBlinkGroup',
           'NoBlinkGroup',
           'AllContactsBlinkGroup',
           'HistoryBlinkGroup',
           'MissedCallsBlinkGroup',
           'OutgoingCallsBlinkGroup',
           'IncomingCallsBlinkGroup',
           'AddressBookBlinkGroup',
           'UnreadBlinkGroup',
           'Avatar',
           'DefaultUserAvatar',
           'DefaultMultiUserAvatar',
           'PresenceContactAvatar',
           'ContactListModel',
           'SearchContactListModel',
           'presence_status_for_contact',
           'presence_status_icons']

from AppKit import (NSAlertAlternateReturn,
                    NSAlertDefaultReturn,
                        NSApp,
                        NSDragOperationCopy,
                        NSDragOperationGeneric,
                        NSDragOperationMove,
                        NSDragOperationNone,
                        NSEventTrackingRunLoopMode,
                        NSFilenamesPboardType,
                        NSLeftMouseUp,
                        NSOutlineViewDropOnItemIndex,
                        NSOutlineViewItemDidCollapseNotification,
                        NSOutlineViewItemDidExpandNotification,
                        NSPNGFileType,
                        NSRunAlertPanel,
                        NSTIFFCompressionLZW,
                        NSSound)

from Foundation import (NSArray,
                        NSBitmapImageRep,
                        NSBundle,
                        NSData,
                        NSDate,
                        NSEvent,
                        NSImage,
                        NSIndexSet,
                        NSMakeSize,
                        NSMutableIndexSet,
                        NSNotFound,
                        NSMenu,
                        NSNotificationCenter,
                        NSObject,
                        NSRunLoop,
                        NSRunLoopCommonModes,
                        NSString,
                        NSLocalizedString,
                        NSTimer,
                        NSURL,
                        NSWorkspace)
import AddressBook
import objc

import base64
import bisect
import datetime
import glob
import json
import os
import random
import re
import pickle
import string
import unicodedata
import urllib.request, urllib.parse, urllib.error
import uuid
import sys
import time

from application.notification import NotificationCenter, IObserver, NotificationData
from application.python import Null
from application.python.descriptor import classproperty
from application.python.types import Singleton
from application.system import makedirs, unlink
from itertools import chain
from sipsimple.configuration import DuplicateIDError
from sipsimple.configuration.settings import SIPSimpleSettings
from sipsimple.core import FrozenSIPURI, SIPURI, SIPCoreError
from sipsimple.addressbook import AddressbookManager, Contact, ContactURI, Group, unique_id, Policy
from sipsimple.account import Account, AccountManager, BonjourAccount
from sipsimple.payloads import prescontent
from sipsimple.threading.green import run_in_green_thread
from sipsimple.threading import run_in_thread
from sipsimple.util import ISOTimestamp
from twisted.internet.error import ConnectionLost
from zope.interface import implementer

from ContactController import AddContactController, EditContactController
from GroupController import AddGroupController
from AudioSession import AudioSession
from BlinkLogger import BlinkLogger
from HistoryManager import SessionHistory, ChatHistory
from HistoryManager import calls_group_startup_check
from HistoryManager import ensure_call_contact
from HistoryManager import backfill_call_contacts
from HistoryManager import refile_contact_by_addresses
from HistoryManager import BLOCKED_GROUP_KIND, BLOCKED_GROUP_NAME, is_blocked_party, blocked_sync_done, sync_blocked_policy, block_contacts, unblock_contacts
from SIPManager import MWIData
from MergeContactController import MergeContactController
from VirtualGroups import VirtualGroupsManager, VirtualGroup
from PresencePublisher import on_the_phone_activity
from resources import ApplicationData, Resources
from util import allocate_autorelease_pool, format_date, format_uri_type, is_anonymous, log_gui_exception, sipuri_components_from_string, sip_prefix_pattern, strip_addressbook_special_characters, run_in_gui_thread, utc_to_local, call_later
from util import pstn_uri_spellings_for_accounts, canonical_pstn_uri, pstn_e164

status_localized = {
    'busy':      NSLocalizedString("busy", "Label"),
    'available': NSLocalizedString("available", "Label"),
    'away':      NSLocalizedString("away", "Label"),
    'offline':   NSLocalizedString("offline", "Label")
}

ICON_SIZE = 128

# Selecting the Bonjour account no longer hides the other groups: every group
# stays visible, the Bonjour Neighbours group is simply promoted to the top of
# the list. When another (non-Bonjour) account is selected, the Bonjour group
# is demoted to the end of the list instead of being restored to its former
# position. See ContactListModel.moveBonjourGroupFirst /
# moveBonjourGroupLast / positionBonjourGroup and
# ContactWindowController.accountSelectionChanged_.
#
# Set this back to True to get the old behaviour, where selecting Bonjour
# showed only the Bonjour Neighbours group and hid contacts, history,
# favorites, etc.
#
# Notes:
#  - The hiding, when enabled, is display-only filtering: groupsList itself is
#    left untouched, so group ordering, drag & drop indexes, search and any
#    other code that walks groupsList keeps working on the full list.
#  - The filtering happens in ContactListModel.visibleGroupsList; the outline
#    view is refreshed on account switch, so toggling accounts is enough for
#    the change to become visible.
HIDE_OTHER_GROUPS_FOR_BONJOUR_ACCOUNT = False

presence_status_icons = {'away': NSImage.imageNamed_("away"),
                         'busy': NSImage.imageNamed_("busy"),
                         'available': NSImage.imageNamed_("available"),
                         'offline': NSImage.imageNamed_("offline"),
                         'blocked': NSImage.imageNamed_("blocked")
                         }


# The host for an offline Bonjour row. Not a real domain and not routable:
# it carries the instance id and nothing else.
BONJOUR_OFFLINE_DOMAIN = 'bonjour.local'


def bonjour_offline_uri(key):
    """A parseable address for a neighbour who is not on the network.

    Deliberately NOT their last known one. That was a link-local address on
    whatever network the message was written on, handed out by DHCP and
    quite possibly somebody else's by now -- and every contact lookup in the
    application matches on address, so keeping it would let this row answer
    for a stranger.

    When the key IS an address the row has nothing else to be, and it is
    used: a neighbour that advertised no instance id is filed under the
    address it had, and the unread count and conversation clock are looked
    up through contact.uris, which would otherwise miss it. Those rows can
    never be matched to a device again, which is why they exist to be read
    and deleted.

    Otherwise the address is DERIVED FROM THE INSTANCE ID: sip:<id>@bonjour.local.

    A Bonjour neighbour's identity is the instance id, a long-term uuid. The
    sip:user@host:port they answer on is ephemeral -- a link-local address on
    whatever network they were seen from, valid for that session and no longer
    -- and it must never be what a stored contact is. This used to mint
    sip:<8 random characters>@127.0.0.1:5060 instead, which was worse than
    useless: a different address every launch, so the row could not be matched
    to itself between runs, and a loopback host that looks dialable to anything
    that does not know better.

    Deriving it from the id gives a row that is stable across launches, matches
    the conversation it belongs to, and is obviously not somewhere real. It
    exists to be parsed and never to be dialled -- the conversation is
    addressed by instance id, and getBonjourContact(online_only=True) is
    what keeps it away from anything building a route.
    """
    if key and '@' in key:
        return SIPURI.parse(str('sip:%s' % key))
    return SIPURI.parse(str('sip:%s@%s' % (key or 'unknown', BONJOUR_OFFLINE_DOMAIN)))


def bonjour_preferred_transport():
    """The transport a Bonjour conversation should use when it has a choice.

    BonjourAccount().sip.transport, which until now nothing read: the
    setting was in the Preferences panel, it defaulted to tcp, and the
    application ignored it and always took TLS. This makes the control mean
    what it says.

    TCP is the default because Bonjour is link-local. TLS over a
    link-local address authenticates nothing -- there is no name to verify
    against and no CA that has heard of a neighbour's self-signed
    certificate -- so it costs a handshake to prove nothing, and it is the
    transport most likely to fail outright between two different builds.
    """
    try:
        transport = str(BonjourAccount().sip.transport or '').lower()
    except Exception as e:
        BlinkLogger().log_error('Cannot read the Bonjour transport setting: %s' % e)
        transport = ''
    return transport if transport in ('tcp', 'tls', 'udp') else 'tcp'


def bonjour_transport_rank(transport):
    """How much this announcement is wanted; higher wins.

    A neighbour announces itself over every transport it supports and each
    one arrives as its own record, so a row is repeatedly offered a
    different address for the same machine and has to decide whether to
    move. The configured transport wins; the rest are ranked below it in a
    fixed order so the choice between two also-rans is at least stable.

    Nothing is excluded. A neighbour that announces only the transport we
    did not ask for is still that neighbour, and refusing to show them
    would look exactly like them not being on the network.
    """
    transport = str(transport or '').lower()
    preferred = bonjour_preferred_transport()
    if transport == preferred:
        return 3
    order = {'tls': 2, 'tcp': 1, 'udp': 0}
    return order.get(transport, -1)


def bonjour_person_name(name):
    """A neighbour's name without the computer it was announced from.

    Discovery labels a neighbour "Name (host)", because for a long time
    that suffix was the only thing telling two machines of one person
    apart. The computer now has a line of its own in the conversation
    header, so carrying it in the name as well says it twice and pushes
    the name towards truncation in every list that draws it.
    """
    text = str(name or '').strip()
    match = re.match(r'^(?P<name>.+?)\s*\([^()]*\)$', text)
    return match.group('name') if match else text


# {instance id: {'name': ..., 'computer': ..., 'seen': ...}} for every
# Bonjour neighbour this machine has ever discovered. Local, and local on
# purpose: an address book contact would be replicated to XCAP, and there is
# no server behind a link-local network to replicate to -- these facts are
# about machines on whatever LAN this one is plugged into today.
#
# Recorded when a neighbour comes online, because that is the only moment
# both facts are true and available. History is not a substitute: the
# computer name only ever reaches the table inside the display name of an
# OUTGOING row, so a conversation where we only received carries no record
# of which machine it was with.
# How each group is sorted, chosen with the control on its header. A view
# preference of this device, so a local file keyed by group id and never the
# address book: nothing is synced. A group not in it sorts its default way.
GROUP_SORT_FILE = 'group_sort.json'
GROUP_SORT_NAME = 'name'
GROUP_SORT_RECENT = 'recent'
GROUP_SORT_UNREAD = 'unread'
GROUP_SORT_MODES = (GROUP_SORT_NAME, GROUP_SORT_RECENT, GROUP_SORT_UNREAD)
_group_sort_modes = None


def group_sort_modes():
    """{group id: sort mode}, read once and kept."""
    global _group_sort_modes
    if _group_sort_modes is None:
        _group_sort_modes = {}
        try:
            with open(ApplicationData.get(GROUP_SORT_FILE), 'r') as f:
                stored = json.load(f)
        except (IOError, OSError):
            pass                        # never written yet; not a fault
        except Exception as e:
            BlinkLogger().log_error('Cannot read the group sort orders: %s' % e)
        else:
            if isinstance(stored, dict):
                _group_sort_modes = dict((str(k), v) for k, v in stored.items() if v in GROUP_SORT_MODES)
    return _group_sort_modes


def set_group_sort_mode(group_id, mode):
    modes = group_sort_modes()
    if mode is None:
        modes.pop(group_id, None)
    else:
        modes[group_id] = mode
    try:
        with open(ApplicationData.get(GROUP_SORT_FILE), 'w') as f:
            json.dump(modes, f, indent=1, sort_keys=True)
    except Exception as e:
        BlinkLogger().log_error('Cannot save the group sort orders: %s' % e)


BONJOUR_NEIGHBOURS_FILE = 'bonjour_neighbours.json'
_bonjour_neighbours = None


def bonjour_neighbours():
    """The remembered neighbours, read once and kept."""
    global _bonjour_neighbours
    if _bonjour_neighbours is None:
        _bonjour_neighbours = {}
        path = ApplicationData.get(BONJOUR_NEIGHBOURS_FILE)
        try:
            with open(path, 'r') as f:
                stored = json.load(f)
        except (IOError, OSError):
            pass                        # never written yet; not a fault
        except Exception as e:
            BlinkLogger().log_error('Cannot read the remembered Bonjour neighbours: %s' % e)
        else:
            if isinstance(stored, dict):
                _bonjour_neighbours = stored
    return _bonjour_neighbours


def _write_bonjour_neighbours(known):
    try:
        with open(ApplicationData.get(BONJOUR_NEIGHBOURS_FILE), 'w') as f:
            json.dump(known, f, indent=1)
        return True
    except Exception as e:
        BlinkLogger().log_error('Cannot save the remembered Bonjour neighbours: %s' % e)
        return False


def remember_bonjour_neighbour(id, name, computer):
    """Note who a neighbour is while they are here to be asked.

    Written through on every change rather than at quit: the application is
    not always closed politely, and losing this means a row whose second
    line cannot say which machine it was.

    The nickname is not touched. It is the user's answer to the same
    question and it outranks this one, so a neighbour reappearing must not
    quietly undo a rename.
    """
    if not id:
        return
    known = bonjour_neighbours()
    previous = known.get(id) or {}
    entry = dict(previous)
    entry.update({'name': str(name or ''), 'computer': str(computer or ''),
                  'seen': str(ISOTimestamp.now())})
    if previous.get('name') == entry['name'] \
            and previous.get('computer') == entry['computer']:
        return                          # nothing new to write
    known[id] = entry
    _write_bonjour_neighbours(known)


def rename_bonjour_neighbour(id, nickname):
    """Call a neighbour what the user wants to call them.

    A Bonjour row is not an address book entry -- there is nothing to edit,
    and deliberately so, because an address book entry would be replicated
    to a server that does not exist for a link-local network. But the name
    it shows is whatever the far end chose to announce, which is often a
    machine's idea of a person ("Unknown", a login name, the same name on
    two computers), and the user had no way to correct it.

    Kept beside the announced name rather than replacing it, so clearing
    the nickname restores what discovery says instead of leaving the row
    with no name at all.

    Returns True when something changed.
    """
    if not id:
        return False
    known = bonjour_neighbours()
    entry = dict(known.get(id) or {})
    nickname = str(nickname or '').strip()
    if nickname == str(entry.get('nickname') or ''):
        return False
    if nickname:
        entry['nickname'] = nickname
    else:
        entry.pop('nickname', None)
    known[id] = entry
    _write_bonjour_neighbours(known)
    BlinkLogger().log_info('Bonjour neighbour %s is now called %s'
                           % (id, nickname or 'by the name it announces'))
    return True


def bonjour_nickname(id):
    """What the user calls this neighbour, or '' if they have not said."""
    return str((bonjour_neighbours().get(str(id or '')) or {}).get('nickname') or '')


def bonjour_display_name(id, announced=None):
    """The name to show for a neighbour: theirs unless the user renamed them.

    Falls back to the name recorded the last time this neighbour was on the
    network, so a caller who has only the instance id -- a banner about a
    message that arrived with the conversation closed, a bubble replayed
    from history -- still has a name to show rather than a UUID.
    """
    if not announced:
        announced = (bonjour_neighbours().get(str(id or '')) or {}).get('name')
    return bonjour_nickname(id) or bonjour_person_name(announced)


def bonjour_identity(id, computer=None):
    """Which machine this is: the instance id, and the computer it runs on.

    Two machines of the same person carry the same name, and -- as this
    application's own history shows -- one person reinstalling gets a new
    instance id on the SAME computer, so neither half identifies a
    conversation on its own. Both, or two of them read alike.

    For the conversation header, which has the width for it. The contact
    row says only whether they are here.
    """
    known = bonjour_neighbours().get(str(id or ''), {})
    computer = computer or known.get('computer') or ''
    identity = str(id or '')
    return '%s @ %s' % (identity, computer) if computer else identity


def is_own_bonjour_id(id):
    """Whether this instance id is this very application.

    settings.instance_id is what we advertise, so a record carrying it is
    our own announcement coming back off the network. Compared bare
    because the URN form is what travels and the bare form is what is
    stored.
    """
    try:
        from SMSWindowManager import bare_instance_id
        mine = bare_instance_id(SIPSimpleSettings().instance_id)
    except Exception:
        return False
    other = bare_instance_id(id)
    return bool(mine) and mine == other


def bonjour_offline_detail(id=None):
    """The second line of an offline neighbour's row in the contact list.

    A live neighbour's row shows their presence note or their address
    there. Neither is available or true for one who has left the network,
    and which machine they were is a question for the conversation header,
    not for a list the user is scanning. Offline is the fact.
    """
    return NSLocalizedString("Offline", "Contact detail")


def presence_status_for_contact(contact, uri=None):
    status = None
    if contact is None:
        return status
    if uri is None:
        if isinstance(contact, BonjourBlinkContact):
            status = contact.presence_state
        elif isinstance(contact, BlinkPresenceContact) and contact.contact is not None:
            if contact.presence_state['status']['busy']:
                status = 'busy'
            elif contact.presence_state['status']['available']:
                status = 'available'
            elif contact.presence_state['status']['away']:
                status = 'away'
            elif contact.contact.presence.policy == 'block':
                return 'blocked'
            elif contact.contact.presence.subscribe:
                status = 'offline'
        elif isinstance(contact, BlinkConferenceContact) and contact.presence_contact is not None:
            if contact.presence_state['status']['busy']:
                status = 'busy'
            elif contact.presence_state['status']['available']:
                status = 'available'
            elif contact.presence_state['status']['away']:
                status = 'away'
            elif contact.presence_contact.contact.presence.policy == 'block':
                status = 'blocked'
            elif contact.presence_contact.contact.presence.subscribe:
                status = 'offline'
        return status
    else:
        try:
            uri = 'sip:%s' % uri
            pidfs = set()
            for value in list(contact.pidfs_map[uri].values()):
                for p in value:
                    pidfs.add(p)

        except KeyError:
            pass
        else:
            basic_status = 'closed'
            available = False
            away = False
            busy = False

            for pidf in pidfs:
                if basic_status == 'closed':
                    basic_status = 'open' if any(service for service in pidf.services if service.status.basic == 'open') else 'closed'

                if available is False:
                    available = any(service for service in pidf.services if service.status.extended == 'available' or (service.status.extended == None and basic_status == 'open'))

                if busy is False:
                    busy = any(service for service in pidf.services if service.status.extended == 'busy')

                if away is False:
                    away = any(service for service in pidf.services if service.status.extended == 'away')

            if busy:
                status = 'busy'
            elif available:
                status = 'available'
            elif away:
                status = 'away'
            else:
                status = 'offline'

        return status


def encode_icon(icon):
    if not icon:
        return None

    try:
        tiff_data = icon.TIFFRepresentation()
        bitmap_data = NSBitmapImageRep.alloc().initWithData_(tiff_data)
        png_data = bitmap_data.representationUsingType_properties_(NSPNGFileType, None)
        return base64.b64encode(png_data.bytes().tobytes()).decode()
    except Exception as e:
        BlinkLogger().log_error('Failed to encode icon: %s' % str(e))
        return None

def decode_icon(data):
    if not data:
        return None

    try:
        data = base64.b64decode(data if isinstance(data, bytes) else data.encode())
        return NSImage.alloc().initWithData_(NSData.alloc().initWithBytes_length_(data, len(data)))
    except Exception as e:
        BlinkLogger().log_error('Failed to decode icon: %s' % str(e))
        return None


class Avatar(object):
    def __init__(self, icon, path=None):
        self.icon = self.scale_icon(icon)
        self.path = path

    @classproperty
    def base_path(cls):
        return ApplicationData.get('photos')

    @classmethod
    def scale_icon(cls, icon):
        size = icon.size()
        if size.width > ICON_SIZE or size.height > ICON_SIZE:
            icon.setScalesWhenResized_(True)
            icon.setSize_(NSMakeSize(ICON_SIZE, ICON_SIZE * size.height/size.width))
        return icon

    def save(self):
        pass

    def delete(self):
        pass


class DefaultUserAvatar(Avatar, metaclass=Singleton):
    def __init__(self):
        filename = 'default_user_icon.tiff'
        path = os.path.join(self.base_path, filename)
        makedirs(os.path.dirname(path))
        if not os.path.isfile(path):
            icon = NSImage.imageNamed_("NSUser")
            icon.setSize_(NSMakeSize(32, 32))
            data = icon.TIFFRepresentationUsingCompression_factor_(NSTIFFCompressionLZW, 1)
            data.writeToFile_atomically_(path, False)
        else:
            icon = NSImage.alloc().initWithContentsOfFile_(path)
        super(DefaultUserAvatar, self).__init__(icon, path)


class PendingWatcherAvatar(Avatar, metaclass=Singleton):
    def __init__(self):
        filename = 'pending_watcher.tiff'
        path = os.path.join(self.base_path, filename)
        makedirs(os.path.dirname(path))
        if not os.path.isfile(path):
            default_path = Resources.get(filename)
            icon = NSImage.alloc().initWithContentsOfFile_(default_path)
            data = icon.TIFFRepresentationUsingCompression_factor_(NSTIFFCompressionLZW, 1)
            data.writeToFile_atomically_(path, False)
        else:
            icon = NSImage.alloc().initWithContentsOfFile_(path)
        super(PendingWatcherAvatar, self).__init__(icon, path)


class BlockedPolicyAvatar(Avatar, metaclass=Singleton):
    def __init__(self):
        filename = 'blocked.png'
        path = os.path.join(self.base_path, filename)
        makedirs(os.path.dirname(path))
        if not os.path.isfile(path):
            default_path = Resources.get(filename)
            icon = NSImage.alloc().initWithContentsOfFile_(default_path)
            data = icon.TIFFRepresentationUsingCompression_factor_(NSTIFFCompressionLZW, 1)
            data.writeToFile_atomically_(path, False)
        else:
            icon = NSImage.alloc().initWithContentsOfFile_(path)
        super(BlockedPolicyAvatar, self).__init__(icon, path)


class DefaultMultiUserAvatar(Avatar, metaclass=Singleton):
    def __init__(self):
        filename = 'default_multi_user_icon.tiff'
        path = os.path.join(self.base_path, filename)
        makedirs(os.path.dirname(path))
        if not os.path.isfile(path):
            icon = NSImage.imageNamed_("NSEveryone")
            icon.setSize_(NSMakeSize(32, 32))
            data = icon.TIFFRepresentationUsingCompression_factor_(NSTIFFCompressionLZW, 1)
            data.writeToFile_atomically_(path, False)
        else:
            icon = NSImage.alloc().initWithContentsOfFile_(path)
        super(DefaultMultiUserAvatar, self).__init__(icon, path)


class PresenceContactAvatar(Avatar):

    @classmethod
    def from_contact(cls, contact):
        """The picture a contact is drawn with. docs/CONTACT-AVATARS.md, "Display".

        A picture the user set has priority; without one, the icon learned
        from presence; without that, the initials (DefaultUserAvatar):

          1. a picture the user just set, waiting to be uploaded (local file,
             avatar_pending)
          2. the picture in account storage -- only user-set pictures are
             ever uploaded
          3. the local file: a user-set picture on an account without
             storage, otherwise the presence icon (presence does not write it
             while icon_info.local says the user set one)
          4. the initials
        """
        path = cls.path_for_contact(contact)
        if not getattr(contact, 'avatar_pending', False):
            try:
                from AccountStorage import AccountStorage
                stored = AccountStorage().avatar_path(contact)
            except Exception as e:
                BlinkLogger().log_error('[avatar] Cannot look up the stored avatar of %s: %s' % (contact.id, e))
                stored = None
            if stored:
                icon = NSImage.alloc().initWithContentsOfFile_(stored)
                if icon:
                    return StoredContactAvatar(icon, stored)
        if not os.path.isfile(path):
            return DefaultUserAvatar()
        icon = NSImage.alloc().initWithContentsOfFile_(path)
        if not icon:
            unlink(path)
            return DefaultUserAvatar()
        return cls(icon, path)

    @classmethod
    def path_for_contact(cls, contact):
        return os.path.join(cls.base_path, '%s.tiff' % contact.id)

    def save(self):
        data = self.icon.TIFFRepresentationUsingCompression_factor_(NSTIFFCompressionLZW, 1)
        data.writeToFile_atomically_(self.path, False)

    def delete(self):
        unlink(self.path)


class StoredContactAvatar(PresenceContactAvatar):
    """A picture out of the account storage cache.

    The file belongs to the cache, not to the contact: saving or deleting
    it is AccountStorage's business, never the editor's.
    """

    def save(self):
        pass

    def delete(self):
        pass


def presence_note_text(note):
    """A PIDF note's text, or None when it has nothing to say.

    A note element with no content still parses to a Note object, so it
    cannot be tested for truth or handed to str() -- both say it is there
    and the second gives back the word "None".
    """
    if note is None:
        return None
    value = getattr(note, 'value', note)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class BlinkContact(NSObject):
    """Basic Contact representation in Blink UI"""
    editable = True
    deletable = True
    auto_answer = False
    default_preferred_media = 'messages'
    dealloc_timer = None
    destroyed = False
    contact = None

    def __new__(cls, *args, **kwargs):
        return cls.alloc().init()

    def __init__(self, uri, uri_type=None, name=None, icon=None, start_time=None):
        self.id = None
        self.uris = [ContactURI(uri=uri, type=(uri_type or 'sip').lower())]     # stored lowercase, shown through format_uri_type
        self.name = name or self.uri
        self.detail = self.uri
        self.start_time = start_time
        if icon is not None:
            self.avatar = Avatar(icon)
        else:
            self.avatar = DefaultUserAvatar()
        self._set_username_and_domain()

    def _get_detail(self):
        detail = self.__dict__.get('detail', None)
        if detail is None:
            detail = NSString.stringWithString_('')
        return detail

    def _set_detail(self, value):
        if value.startswith("b'"):
            # Workaround bug in bonjour note setting that sets the note wrong
            value = value[2:-1]
        self.__dict__['detail'] = NSString.stringWithString_(value)

    detail = property(_get_detail, _set_detail)
    del _get_detail, _set_detail


    @property
    def icon(self):
        return self.avatar.icon

    @property
    def uri(self):
        if self.uris:
            return self.uris[0].uri
        else:
            return ''

    @property
    def preferred_media(self):
        uri = str(self.uri)
        if not uri.startswith(('sip:', 'sips:')):
            uri = 'sip:'+uri
        try:
            uri = SIPURI.parse(uri)
        except SIPCoreError:
            return self.default_preferred_media
        else:
            return uri.parameters.get('session-type', self.default_preferred_media)

    def dealloc(self):
        self.avatar = None
        self.contact = None
        objc.super(BlinkContact, self).dealloc()

    @objc.python_method
    @run_in_gui_thread
    def destroy(self):
        if self.destroyed:
            return
        self.destroyed = True
        # workaround to keep the object alive as cocoa still sends delegate outline view messages to deallocated contacts
        self.dealloc_timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(2.0, self, "deallocTimer:", None, False)
        NSRunLoop.currentRunLoop().addTimer_forMode_(self.dealloc_timer, NSRunLoopCommonModes)
        NSRunLoop.currentRunLoop().addTimer_forMode_(self.dealloc_timer, NSEventTrackingRunLoopMode)
        self.retain()

    def deallocTimer_(self, timer):
        if self.dealloc_timer:
            self.dealloc_timer.invalidate()
            self.dealloc_timer = None
        self.release()

    @objc.python_method
    def _set_username_and_domain(self):
        # save username and domain to speed up name lookups in the contacts list
        uri_string = self.uri
        if '@' in uri_string:
            self.username = uri_string.partition("@")[0]
            self.username = sip_prefix_pattern.sub("", self.username)
            domain = uri_string.partition("@")[-1]
            self.domain = domain if ':' not in domain else domain.partition(":")[0]
        else:
            self.username = uri_string.partition(":")[0] if ':' in uri_string else uri_string
            default_account = AccountManager().default_account
            self.domain = default_account.id.domain if default_account is not None and default_account is not BonjourAccount() else ''

    def copyWithZone_(self, zone):
        return self

    @objc.python_method
    def __str__(self):
        return "<%s: %s>" % (self.__class__.__name__, self.uri)

    __repr__ = __str__

    @objc.python_method
    def __contains__(self, text):
        text = text.lower()
        return any(text in item for item in chain((uri.uri.lower() for uri in self.uris), (self.name.lower(),)))

    @objc.python_method
    def split_uri(self, uri):
        if isinstance(uri, (FrozenSIPURI, SIPURI)):
            return (uri.user or '', uri.host or '')
        elif '@' in uri:
            uri = sip_prefix_pattern.sub("", uri)
            user, _, host = uri.partition("@")
            host = host.partition(":")[0]
            return (user, host)
        else:
            user = uri.partition(":")[0] if uri else ''
            return (user, '')

    @objc.python_method
    def matchesURI(self, uri, exact_match=False):
        if isinstance(uri, SIPURI):
            uri = '%s@%s' % (uri.user.decode(), uri.host.decode())

        def match(me, candidate, exact_match=False):
            # check exact match
            if not len(candidate[1]):
                if me[0].startswith(candidate[0]):
                    return True
            else:
                if (me[0], me[1]) == (candidate[0], candidate[1]):
                    return True
                if exact_match:
                    return False

            # check when a phone number, if the end matches
            # remove special characters used by Address Book contacts
            me_username=strip_addressbook_special_characters(me[0])

            # remove leading plus if present
            me_username = me_username.lstrip("+")

            # first strip leading + from the candidate
            candidate_username = candidate[0].lstrip("+")

            # then strip leading 0s from the candidate
            candidate_username = candidate_username.lstrip("0")

            # now check if they're both numbers
            if any(d not in "1234567890" for d in me_username + candidate_username) or not me_username or not candidate_username:
                return False

            # check if the trimmed candidate matches the end of the username if the number is long enough
            return len(candidate_username) > 7 and me_username.endswith(candidate_username)

        candidate = self.split_uri(uri)
        if match((self.username, self.domain), candidate, exact_match):
            return True

        if hasattr(self, 'organization'):
            if self.organization is not None and str(uri).lower() in self.organization.lower():
                return True

        if hasattr(self, 'job_title'):
            if self.job_title is not None and str(uri).lower() in self.job_title.lower():
                return True

        if hasattr(self, 'note'):
            if self.note is not None and str(uri).lower() in self.note.lower():
                return True
        try:
            return any(match(self.split_uri(item.uri), candidate, exact_match) for item in self.uris if item.uri)
        except TypeError:
            return False


@implementer(IObserver)
class BlinkConferenceContact(BlinkContact):
    """Contact representation for conference drawer UI"""

    def __init__(self, uri, name=None, icon=None, presence_contact=None):
        objc.super(BlinkConferenceContact, self).__init__(uri, name=name, icon=icon)
        self.active_media = []
        self.presence_contact = presence_contact
        if presence_contact is not None:
            NotificationCenter().add_observer(self, name="BlinkContactPresenceHasChanged", sender=self.presence_contact)
        self.presence_note = None
        self.updatePresenceState()

    def setPresenceContact_(self, presence_contact):
        if self.presence_contact is None and presence_contact is not None:
            NotificationCenter().add_observer(self, name="BlinkContactPresenceHasChanged", sender=presence_contact)
        elif self.presence_contact is not None and presence_contact is None:
            NotificationCenter().remove_observer(self, name="BlinkContactPresenceHasChanged", sender=self.presence_contact)
        self.presence_contact = presence_contact
        self.updatePresenceState()

    @objc.python_method
    @run_in_gui_thread
    def destroy(self):
        if self.presence_contact is not None:
            NotificationCenter().remove_observer(self, name="BlinkContactPresenceHasChanged", sender=self.presence_contact)
            self.presence_contact = None
        objc.super(BlinkConferenceContact, self).destroy()

    @objc.python_method
    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    @objc.python_method
    def _NH_BlinkContactPresenceHasChanged(self, notification):
        self.updatePresenceState()

    @objc.python_method
    def init_presence_state(self):
        self.presence_state = { 'presence_notes': [],
                                'status': { 'available':     False,
                                            'away':          False,
                                            'busy':          False
                                          }
                              }

    @objc.python_method
    def setPresenceNote(self):
        presence_notes = self.presence_state['presence_notes']
        if presence_notes:
            if self.presence_note is None:
                self.presence_note = presence_notes[0]
            else:
                try:
                    index = presence_notes.index(self.presence_note)
                except ValueError:
                    self.presence_note = presence_notes[0]
                else:
                    try:
                        self.presence_note = presence_notes[index+1]
                    except IndexError:
                        self.presence_note = presence_notes[0]
            detail = self.presence_note if self.presence_note else '%s' % (self.uri or '')
        else:
            detail = '%s' % (self.uri or '')

        if detail != self.detail:
            self.detail = detail

    @objc.python_method
    @run_in_gui_thread
    def updatePresenceState(self):
        self.init_presence_state()

        if self.presence_contact is None:
            return
        pidfs = []
        try:
            pidfs = self.presence_contact.pidfs
        except KeyError:
            pass

        presence_notes = []
        basic_status = 'closed'

        for pidf in pidfs:
            if basic_status == 'closed':
                basic_status = 'open' if any(service for service in pidf.services if service.status.basic == 'open') else 'closed'

            if self.presence_state['status']['available'] is False:
                self.presence_state['status']['available'] = any(service for service in pidf.services if service.status.extended == 'available' or (service.status.extended == None and basic_status == 'open'))

            if self.presence_state['status']['busy'] is False:
                self.presence_state['status']['busy'] = any(service for service in pidf.services if service.status.extended == 'busy')

            if self.presence_state['status']['away'] is False:
                self.presence_state['status']['away'] = any(service for service in pidf.services if service.status.extended == 'away')

            presence_notes = (note for service in pidf.services for note in service.notes if note)

        pidfs = None

        notes = list(str(note) for note in presence_notes)
        self.presence_state['presence_notes'] = notes

        self.setPresenceNote()

        NotificationCenter().post_notification("BlinkConferenceContactPresenceHasChanged", sender=self)


class BlinkHistoryViewerContact(BlinkConferenceContact):
    pass


class BlinkMyselfConferenceContact(BlinkContact):
    """Contact representation for conference drawer UI for myself"""

    def __init__(self, account, name=None):
        if account is BonjourAccount():
            uri = '%s@%s' % (account.uri.user.decode(), account.uri.host.decode())
        else:
            uri = '%s@%s' % (account.id.username, account.id.domain)
        self.account = account

        own_icon = None
        path = NSApp.delegate().contactsWindowController.iconPathForSelf()
        if path:
            own_icon = NSImage.alloc().initWithContentsOfFile_(path)

        name = name or account.display_name or uri

        objc.super(BlinkMyselfConferenceContact, self).__init__(uri, name=name, icon=own_icon)
        self.active_media = []
        self.presence_note = None


class BlinkPendingWatcher(BlinkContact):
    """Contact representation for a pending watcher"""
    editable = False
    deletable = False

    def __init__(self, watcher):
        uri = sip_prefix_pattern.sub('', watcher.sipuri)
        objc.super(BlinkPendingWatcher, self).__init__(uri, name=watcher.display_name)
        self.avatar = PendingWatcherAvatar()


class BlinkBlockedPresenceContact(BlinkContact):
    """Contact representation for a blocked policy contact"""
    editable = False
    deletable = True

    def __init__(self, policy):
        self.policy = policy
        uri = policy.uri
        name = policy.name
        objc.super(BlinkBlockedPresenceContact, self).__init__(uri, name=name)
        self.avatar = BlockedPolicyAvatar()

    @objc.python_method
    @run_in_gui_thread
    def destroy(self):
        self.policy = None
        objc.super(BlinkBlockedPresenceContact, self).destroy()


class BlinkPresenceContactAttribute(object):
    def __init__(self, name):
        self.name = name

    def __get__(self, obj, objtype):
        if obj is None:
            return self
        try:
            return getattr(obj.contact, self.name, None)
        except AttributeError:
            return None

    def __set__(self, obj, value):
        if obj.contact is not None:
            setattr(obj.contact, self.name, value)
            obj.contact.save()


@implementer(IObserver)
class BlinkPresenceContact(BlinkContact):
    """Contact representation with Presence Enabled"""

    auto_answer = BlinkPresenceContactAttribute('auto_answer')
    name = BlinkPresenceContactAttribute('name')
    uris = BlinkPresenceContactAttribute('uris')
    organization = BlinkPresenceContactAttribute('organization')

    # The same address is wrapped by more than one GUI contact at a time (the
    # entry in its own group, the All Contacts mirror, the online contacts
    # group), and each of them handles the same PIDF, so one transition
    # produces one identical log line per wrapper. Keyed by the line itself,
    # holding the monotonic time it was written, so an exact repeat arriving
    # right after the first is dropped instead of printed again.
    _logged_presence_lines = {}
    _presence_log_dedupe_interval = 2.0

    def __init__(self, contact, log_presence_transitions=False):
        self.log_presence_transitions = log_presence_transitions
        self.contact = contact
        self.old_devices = []
        self.avatar = PresenceContactAvatar.from_contact(contact)
        # TODO: how to handle xmmp: uris?
        #uri = self.uri.replace(';xmpp', '') if self.uri_type is not None and self.uri_type.lower() == 'xmpp' and ';xmpp' in self.uri else self.uri
        self.detail = '%s' % (self.uri or '')
        self._set_username_and_domain()
        self.presence_note = None
        # When the newest device last reported, from the PIDF's own service
        # timestamp -- not the remote device's wall clock, which is what
        # local_time carries and is a different fact entirely.
        self.presence_timestamp = None
        self.old_presence_status = None
        self.old_presence_note = None
        self.old_resource_state = None
        self.pidfs_map = {}
        self.init_presence_state()
        self.timer = None
        self.application_will_end = False
        NotificationCenter().add_observer(self, name="SIPAccountDidDeactivate")
        NotificationCenter().add_observer(self, name="CFGSettingsObjectDidChange")
        NotificationCenter().add_observer(self, name="SIPApplicationWillEnd")
        NotificationCenter().add_observer(self, name="SystemDidWakeUpFromSleep")
        NotificationCenter().add_observer(self, name="BlinkPresenceFailed")
        
    @property
    def id(self):
        return self.contact.id

    @property
    def uri(self):
        # `and self.default_uri.uri`, not just `is not None`: a default that
        # points at a URI entry carrying no address is worse than no default,
        # because it shadows the real ones -- and the row's second line is
        # this value, so it rendered the word "None" under the contact's name.
        if self.default_uri is not None and self.default_uri.uri:
            return self.default_uri.uri
        try:
            uri = next(iter(self.contact.uris))
        except (StopIteration, AttributeError):
            return ''
        else:
            return uri.uri or ''

    @property
    def uri_type(self):
        if self.default_uri is not None:
            return self.default_uri.type or 'SIP'
        try:
            uri = next(iter(self.contact.uris))
        except (StopIteration, AttributeError):
            return 'SIP'
        else:
            return uri.type or 'SIP'

    @property
    def pidfs(self):
        pidfs = set()
        for key in list(self.pidfs_map.keys()):
            for account in list(self.pidfs_map[key].keys()):
                pidfs_for_account = self.pidfs_map[key][account]
                found = False
                for pidf in pidfs_for_account:
                    for old_pidf in pidfs:
                        if old_pidf == pidf:
                            found = True
                    if not found:
                        pidfs.add(pidf)
        return pidfs

    def _get_favorite(self):
        group = favorites_group()
        return group is not None and self.contact.id in group.contacts

    def _set_favorite(self, value):
        group = favorites_group(create=True)
        operation = group.contacts.add if value else group.contacts.remove
        try:
            operation(self.contact)
        except ValueError:
            pass
        else:
            group.save()

    favorite = property(_get_favorite, _set_favorite)
    del _get_favorite, _set_favorite

    def _get_preferred_media(self):
        uri = str(self.uri)
        if not uri.startswith(('sip:', 'sips:')):
            uri = 'sip:'+uri
        try:
            uri = SIPURI.parse(uri)
        except SIPCoreError:
            return self.contact.preferred_media
        else:
            return uri.parameters.get('session-type', self.contact.preferred_media)

    def _set_preferred_media(self, value):
        self.contact.preferred_media = value
        self.contact.save()

    preferred_media = property(_get_preferred_media, _set_preferred_media)
    del _get_preferred_media, _set_preferred_media

    def _get_default_uri(self):
        try:
            return self.contact.uris.default if self.contact is not None else None
        except AttributeError:
            return None

    def _set_default_uri(self, value):
        self.contact.uris.default = value
        self.contact.save()

    default_uri = property(_get_default_uri, _set_default_uri)
    del _get_default_uri, _set_default_uri

    @objc.python_method
    def account_has_pidfs_for_uris(self, account, uris):
        for key in (key for key in self.pidfs_map.keys() if key in uris):
            if account in self.pidfs_map[key]:
                return True
        return False

    @objc.python_method
    def init_presence_state(self):
        self.presence_state = { 'pending_authorizations':    {},
                                'status': { 'available':     False,
                                            'away':          False,
                                            'busy':          False,
                                            'offline':       False
                                          },
                                'devices': {},
                                'urls': [],
                                'time_offset': None
        }

    def presenceNoteTimer_(self, timer):
        self.setPresenceNote()

    @objc.python_method
    def clone_presence_state(self, other=None):
        if not NSApp.delegate().contactsWindowController.ready:
            return

        model = NSApp.delegate().contactsWindowController.model
        if other is None:
            try:
                other = next(item for item in model.all_contacts_group.contacts if item.contact == self.contact)
            except StopIteration:
                return

        self.pidfs_map = other.pidfs_map.copy()
        self.presence_state = other.presence_state.copy()
        self.presence_note = other.presence_note
        self.setPresenceNote()
        if other.timer is not None and other.timer.isValid():
            self.timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(10.0, self, "presenceNoteTimer:", None, True)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSRunLoopCommonModes)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSEventTrackingRunLoopMode)

    @objc.python_method
    @run_in_gui_thread
    def destroy(self):
        NotificationCenter().discard_observer(self, name="SIPAccountDidDeactivate")
        NotificationCenter().discard_observer(self, name="CFGSettingsObjectDidChange")
        NotificationCenter().discard_observer(self, name="SIPApplicationWillEnd")
        NotificationCenter().discard_observer(self, name="BlinkPresenceFailed")
        NotificationCenter().discard_observer(self, name="SystemDidWakeUpFromSleep")
        #NotificationCenter().discard_observer(self, name="SIPAccountGotPresenceState")

        if self.timer:
            self.timer.invalidate()
        self.timer = None
        self.pidfs_map = {}
        objc.super(BlinkPresenceContact, self).destroy()

    @objc.python_method
    @run_in_gui_thread
    def reloadModelItem(self, item):
        NSApp.delegate().contactsWindowController.model.contactOutline.reloadItem_reloadChildren_(item, True)

    @objc.python_method
    def purge_pidfs_for_account(self, account):
        changes = False
        for key, value in self.pidfs_map.copy().items():
            for acc in list(value.keys()):
                if acc == account:
                    try:
                        del self.pidfs_map[key][account]
                    except KeyError:
                        pass
                    else:
                        changes = True

        for key, value in self.pidfs_map.copy().items():
            if not value:
                try:
                    del self.pidfs_map[key]
                except KeyError:
                    pass
                else:
                    changes = True

        self.handle_pidfs()
        if changes:
            if type(self) is BlinkOnlineContact:
                if not self.pidfs_map:
                    NotificationCenter().post_notification("BlinkOnlineContactMustBeRemoved", sender=self)
                else:
                    NotificationCenter().post_notification("BlinkContactsHaveChanged", sender=self)
            else:
                NotificationCenter().post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def handle_presence_resources(self, resources, account, full_state=False):
        if self.application_will_end:
            return

        changes = False

        if not self.contact:
            return changes

        old_pidfs = self.pidfs
        resources_uris = set()
        for uri, resource in resources.items():
            if not resource.pidf_list:
                #BlinkLogger().log_info('PIDF list for %s is empty' % uri)
                pass
            uri_text = sip_prefix_pattern.sub('', uri)
            try:
                SIPURI.parse(str('sip:%s' % uri_text))
            except SIPCoreError:
                continue

            resources_uris.add(uri_text)
            if self.log_presence_transitions:
                model = NSApp.delegate().contactsWindowController.model
                if resource.state == 'pending':
                    self.presence_state['pending_authorizations'][str(resource.uri)] = account
                    if self.old_resource_state != resource.state:
                        contacts_for_subscription = model.getBlinkContactsForURI(str(resource.uri))
                        if not contacts_for_subscription:
                            BlinkLogger().log_error("We have no contact for subscription of %s to %s" % (account, uri_text))
                        else:
                            BlinkLogger().log_debug("Subscription from %s for account %s is pending" % (account, uri_text))

                elif resource.state == 'terminated':
                    contacts_for_subscription = model.getBlinkContactsForURI(str(resource.uri))
                    if self.old_resource_state != resource.state:
                        if not contacts_for_subscription:
                            BlinkLogger().log_error("We have no contact for subscription of %s to %s" % (account, uri_text))
                        else:
                            BlinkLogger().log_debug("Availability subscription from %s to %s is terminated" % (account, uri_text))


            self.old_resource_state = resource.state

            old_pidf_list_for_uri = []
            if uri not in list(self.pidfs_map.keys()):
                self.pidfs_map[uri] = {}

            try:
                old_pidf_list_for_uri = self.pidfs_map[uri][account]
            except KeyError:
                if resource.pidf_list:
                    #BlinkLogger().log_info('Presence changed, added pidfs for %s: %s' % (uri, resource.pidf_list))
                    self.pidfs_map[uri][account] = resource.pidf_list
                    changes = True
            else:
                if old_pidf_list_for_uri != resource.pidf_list:
                    #BlinkLogger().log_info('Presence changed, updated pidfs for %s: %s' % (uri, resource.pidf_list))
                    self.pidfs_map[uri][account] = resource.pidf_list
                    changes = True

        if full_state:
            # purge old uris
            for uri in list(self.pidfs_map.copy().keys()):
                uri_text = sip_prefix_pattern.sub('', uri)
                if uri_text not in resources_uris:
                    #BlinkLogger().log_info('Presence changed, added uri %s' % uri_text)
                    changes = True
                    try:
                        del self.pidfs_map[uri][account]
                        for key, value in self.pidfs_map.copy().items():
                            if not value:
                                try:
                                    del self.pidfs_map[key]
                                except KeyError:
                                    pass
                    except KeyError:
                        pass

        if len(old_pidfs) == len(self.pidfs) and len(old_pidfs) == 0:
            changes = False

        if old_pidfs != self.pidfs:
            #BlinkLogger().log_info('Presence changed, list of pidfs are different')
            changes = True

        if not changes:
            #BlinkLogger().log_info('Presence did not change')
            return False

        self.handle_pidfs()
        return True

    @objc.python_method
    @allocate_autorelease_pool
    def handle_pidfs(self):
        if self.application_will_end:
            return

        if not self.contact:
            # as a result of pidfs changes we may go offline and some GUI contacts are destroyed
            return
            
        basic_status = 'closed'
        self.init_presence_state()
        has_notes = 0

        _time_offset = None

        devices = {}
        urls = []
        if self.pidfs:
            for pidf in self.pidfs:
                aor = str(urllib.parse.unquote(pidf.entity))
                if not aor.startswith(('sip:', 'sips:')):
                    aor = 'sip:'+aor
                # make a list of latest services
                most_recent_service_timestamp = None
                most_recent_service = None
                most_recent_services = []
                for service in pidf.services:
                    if hasattr(service, 'timestamp') and service.timestamp is not None:
                        if most_recent_service_timestamp is None:
                            # add service
                            most_recent_service_timestamp = service.timestamp.value
                            most_recent_service = service
                        elif service.timestamp.value >= most_recent_service_timestamp:
                            if service.user_input is not None and service.user_input.value == 'idle':
                                # replace older idle with newer
                                if most_recent_service.user_input is not None and most_recent_service.user_input.value == 'idle':
                                    most_recent_service_timestamp = service.timestamp.value
                                    most_recent_service = service
                            else:
                                # replace idle with non-idle
                                if service.status.basic == 'open':
                                    most_recent_service_timestamp = service.timestamp.value
                                    most_recent_service = service
                        elif service.timestamp.value < most_recent_service_timestamp:
                            # replace newer idle with older non-idle
                            if service.user_input is not None and service.user_input.value != 'idle' and most_recent_service.user_input is not None and most_recent_service.user_input.value == 'idle':
                                most_recent_service_timestamp = service.timestamp.value
                                most_recent_service = service
                    else:
                        # services without timestamp will be weighted later
                        most_recent_services.append(service)

                if most_recent_service is not None:
                    most_recent_services.append(most_recent_service)

                if basic_status == 'closed':
                    basic_status = 'open' if any(service for service in pidf.services if service in most_recent_services and service.status.basic == 'open') else 'closed'

                _busy = any(service for service in pidf.services if service in most_recent_services and service.status.extended == 'busy')
                if self.presence_state['status']['busy'] is False:
                    self.presence_state['status']['busy'] = _busy

                _available = any(service for service in pidf.services if service in most_recent_services and service.status.extended == 'available' or (service.status.extended == None and basic_status == 'open'))
                if self.presence_state['status']['available'] is False:
                    self.presence_state['status']['available'] = _available

                _away = any(service for service in pidf.services if service in most_recent_services and service.status.extended == 'away')
                if self.presence_state['status']['away'] is False:
                    self.presence_state['status']['away'] = _away

                _offline = any(service for service in pidf.services if service in most_recent_services and service.status.extended == 'offline')
                if self.presence_state['status']['offline'] is False:
                    self.presence_state['status']['offline'] = _offline

                if _busy:
                    device_wining_status = 'busy'
                elif _available:
                    device_wining_status = 'available'
                elif _away:
                    device_wining_status = 'away'
                else:
                    device_wining_status = 'offline'

                # `if note` tested the Note OBJECT, which is truthy even when
                # it carries no value -- str() on one of those is the literal
                # string 'None', and since a contact's detail line prefers its
                # presence note over its URI, the row rendered the word "None"
                # under the name. Only ever seen on the user's own contact,
                # because only their own devices publish presence to them.
                _presence_open_notes = sorted(text for text in
                                              (presence_note_text(note) for service in pidf.services
                                               if service in most_recent_services and service.status.basic == 'open'
                                               for note in service.notes) if text)
                _presence_closed_notes = sorted(text for text in
                                                (presence_note_text(note) for service in pidf.services
                                                 if service in most_recent_services and service.status.basic == 'closed'
                                                 for note in service.notes) if text)

                _presence_notes =  _presence_closed_notes if device_wining_status == 'offline' else _presence_open_notes

                has_notes += len(_presence_notes)

                for service in pidf.services:
                    if service.homepage is not None and service.homepage.value:
                        urls.append(service.homepage.value)
                    uri_text = sip_prefix_pattern.sub('', aor)

                    caps = set()
                    if service.capabilities is not None:
                        if service.capabilities.audio:
                            caps.add("audio")
                        if service.capabilities.video:
                            caps.add("video")
                        if service.capabilities.message:
                            caps.add("chat")
                        if service.capabilities.file_transfer:
                            caps.add("file-transfer")

                    contact = urllib.parse.unquote(service.contact.value) if service.contact is not None else aor
                    if not contact.startswith(('sip:', 'sips:')):
                        contact = 'sip:'+contact

                    if service in most_recent_services and service.icon is not None:
                        icon = str(service.icon)
                    else:
                        icon = None

                    if service.device_info is not None:
                        if service.device_info.time_offset is not None:
                            _time_offset = datetime.timedelta(minutes=int(service.device_info.time_offset))
                            ctime = datetime.datetime.utcnow() + _time_offset
                            time_offset = int(service.device_info.time_offset)/60.0
                            sign = "+" if time_offset <= 12 else ""
                            time_offset = time_offset - 24 if time_offset > 12 else time_offset
                            if time_offset == int(time_offset):
                                offset_info = '(UTC%s%d%s)' % (sign, time_offset, (service.device_info.time_offset.description is not None and (' (%s)' % service.device_info.time_offset.description) or ''))
                            else:
                                offset_info = '(UTC%s%.1f%s)' % (sign, time_offset, (service.device_info.time_offset.description is not None and (' (%s)' % service.device_info.time_offset.description) or ''))
                            offset_info_text = "%s %s" % (ctime.strftime("%H:%M"), offset_info)
                        else:
                            offset_info = None
                            offset_info_text = None
                        if service.status.extended is not None:
                            device_wining_status = str(service.status.extended)
                        device_text = '%s running %s' % (service.device_info.description, service.device_info.user_agent) if service.device_info.user_agent else service.device_info.description
                        description = service.device_info.description
                        user_agent = service.device_info.user_agent

                    else:
                        device_text = '%s' % service.id
                        description = None
                        user_agent = None
                        offset_info = None
                        offset_info_text = None

                    try:
                        device = devices[service.id]
                    except KeyError:
                        devices[service.id] = {
                            'id'          : service.id,
                            'description' : description,
                            'user_agent'  : user_agent,
                            'contact'     : contact,
                            'location'    : service.map.value if service.map is not None else None,
                            'local_time'  : offset_info_text,
                            'time_offset' : offset_info,
                            'notes'       : _presence_notes,
                            'status'      : device_wining_status,
                            'caps'        : caps,
                            'icon'        : icon,
                            'aor'         : [aor],
                            # .value, not the element itself. ServiceTimestamp
                            # is an XMLDateTimeElement and defines no ordering,
                            # so the max() at the end of handle_pidfs raised
                            # "'>' not supported between instances of
                            # 'ServiceTimestamp'" and took the whole presence
                            # update down with it -- for every device, not just
                            # the one that reported a time. The winning-service
                            # comparison above already reads .value; so does
                            # this now.
                            'timestamp'   : service.timestamp.value if getattr(service, 'timestamp', None) is not None else None
                            }
                    else:
                        device['aor'].append(aor)

                    if self.log_presence_transitions and service in most_recent_services:
                        something_has_changed = False
                        try:
                            old_device = next((device for device in self.old_devices if device['id'] == service.id))
                        except StopIteration:
                            something_has_changed = True
                            pass
                        else:
                            if old_device['status'] != device_wining_status or old_device['notes'] != _presence_notes:
                                something_has_changed = True

                        if something_has_changed and service.id:
                            if self.old_presence_status is None and device_wining_status == 'offline':
                                pass
                            else:
                                log_line = "Availability of device %s of %s (%s) is %s" % (device_text, self.name, uri_text, device_wining_status)
                                BlinkLogger().log_debug(log_line)

            self.presence_state['devices'] = devices
            self.presence_state['urls'] = urls
            self.presence_state['time_offset'] = _time_offset

            if self.log_presence_transitions:
                self.old_devices = list(self.presence_state['devices'].values())

        self.setPresenceNote()
        has_notes = has_notes > 1 or self.presence_state['pending_authorizations']
        if has_notes:
            if self.timer is not None and self.timer.isValid():
                self.timer.invalidate()
            self.timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(10.0, self, "presenceNoteTimer:", None, True)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSRunLoopCommonModes)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSEventTrackingRunLoopMode)
        elif not has_notes and self.timer is not None and self.timer.isValid():
            self.timer.invalidate()
            self.timer = None

        # Get the winning icon
        if not self.contact.icon_info.local:
            available_devices = (dev for dev in devices.values() if dev['status'] == 'available' and dev['icon'] is not None)
            offline_devices = (dev for dev in devices.values() if dev['status'] == 'offline' and dev['icon'] is not None)
            away_devices = (dev for dev in devices.values() if dev['status'] == 'away' and dev['icon'] is not None)
            busy_devices = (dev for dev in devices.values() if dev['status'] == 'busy' and dev['icon'] is not None)
            try:
                wining_dev = next(chain(busy_devices, available_devices, away_devices, offline_devices))
            except StopIteration:
                wining_icon = None
            else:
                wining_icon = wining_dev['icon']
            self._process_icon(wining_icon)

        if self.presence_state['status']['busy']:
            status = 'busy'
        elif self.presence_state['status']['available']:
            status = 'available'
        elif self.presence_state['status']['away']:
            status = 'away'
        else:
            status = 'offline'

        all_uris = list(uri.uri for uri in self.uris if '@' in uri.uri)

        if self.old_presence_status is not None:
            if self.old_presence_status != status or self.old_presence_note != self.presence_note:
                if self.old_presence_status == 'offline' and status == 'offline':
                    pass
                elif self.old_presence_status == status:
                    pass
                else:
                    if self.old_presence_status != status:
                        log_line = 'Availability of %s changed from %s to %s' % (self.name, self.old_presence_status, status)
                        BlinkLogger().log_info(log_line)

                    if self.old_presence_note != self.presence_note:
                        log_line = 'Presence note of %s changed from %s to %s' % (self.name, self.old_presence_note, self.presence_note)
                        BlinkLogger().log_info(log_line)

                    if status in ('available', 'offline') and self.name:
                        notify = True
                        now = int(time.time())
                        if NSApp.delegate().wake_up_timestamp is not None:
                            if now - NSApp.delegate().wake_up_timestamp < 60:
                                notify = False
                        if NSApp.delegate().ip_change_timestamp is not None:
                            if now - NSApp.delegate().ip_change_timestamp < 60:
                                notify = False
                        if NSApp.delegate().transport_lost_timestamp is not None:
                            if now - NSApp.delegate().transport_lost_timestamp < 60:
                                notify = False
                        
                        if not notify:
                            log_line = 'Presence notify for %s skipped because network is not yet stable' % self.name
                            BlinkLogger().log_debug(log_line)
        
                        # discard myself
                        for _account in AccountManager().iter_accounts():
                            for _uri in all_uris:
                                if _uri == _account.id:
                                    notify = False
                                    break

                        # TODO don't send notifications if transports are dead -adi
                        # this is happening too often when network flips, need to throttle this - adi
                        notify = False

                        if notify:
                            nc_title = NSLocalizedString("%s's Availability", "System notification title") % self.name
                            nc_body = NSLocalizedString("%s is now ", "Person name") % self.name + status_localized[status]
                            if status == "available":
                                NSApp.delegate().gui_notify(nc_title, nc_body)
                            settings = SIPSimpleSettings()
                            if settings.sounds.play_presence_sounds:
                                if status == "available":
                                    NSSound.soundNamed_("online").play()
                                elif status == "offline":
                                    NSSound.soundNamed_("offline").play()

                    if status == 'available':
                        NotificationCenter().post_notification("BlinkContactBecameAvailable", sender=self.contact)

        # The newest time any device reported, as a real timestamp rather
        # than text baked into a note.
        stamps = [device['timestamp'] for device in devices.values() if device.get('timestamp')]
        try:
            self.presence_timestamp = max(stamps) if stamps else None
        except TypeError:
            # Belt, because the cost of getting this wrong is out of all
            # proportion to the value: one device reporting something that
            # cannot be ordered must not abort the presence update for every
            # other device on the account.
            BlinkLogger().log_error('Cannot order the presence timestamps %r' % (stamps,))
            self.presence_timestamp = None

        self.logPresenceUpdate(status, devices)

        # Captured before the old values are overwritten: the notification is
        # about a TRANSITION, and a receiver that has to read old_* off the
        # sender arrives too late to see one.
        previous_status, previous_note = self.old_presence_status, self.old_presence_note
        self.old_presence_status = status
        self.old_presence_note = self.presence_note

        NotificationCenter().post_notification(
            "BlinkContactPresenceHasChanged", sender=self,
            data=NotificationData(status=status, previous_status=previous_status,
                                  note=self.presence_note, previous_note=previous_note,
                                  uris=[str(uri.uri) for uri in getattr(self.contact, 'uris', ())
                                        if uri.uri],
                                  timestamp=self.presence_timestamp))

    @objc.python_method
    def logPresenceUpdate(self, status, devices):
        """One line per contact whose presence actually changed.

        handle_pidfs runs on every PIDF from every device of every contact,
        so logging each call floods the log and hides the transitions. Only a
        changed status or note is reported, which is also exactly what moves
        the second line of a contact row: `detail` prefers the presence note
        over the URI, so a note appearing, changing or emptying is what the
        user sees change under the name.
        """
        if status == self.old_presence_status and self.presence_note == self.old_presence_note:
            return
        # "We did not know, and the answer is offline" is not an event.
        # Tearing down an account's subscriptions walks every contact and
        # resets it to offline, so disabling one account wrote a line per
        # address in the book -- two thirds of every presence line in the
        # log came from this one shape. Nothing else is suppressed: a first
        # sighting as available, away or busy still logs, and a contact that
        # HAS been heard from going offline is a real transition and logs
        # too.
        if self.old_presence_status is None and status == 'offline':
            return
        try:
            # Counted here rather than taken from handle_pidfs's `has_notes`:
            # that name starts as a count and is rebound to
            # `has_notes > 1 or self.presence_state['pending_authorizations']`
            # before this runs, so by now it is a bool or a dict. Deriving the
            # number from the devices being reported cannot drift from them.
            note_count = sum(len(device.get('notes') or []) for device in devices.values())
            summary = ', '.join(
                '%s=%s%s' % (device.get('user_agent') or device.get('id') or '?',
                             device.get('status'),
                             ' note=%r' % device['notes'][0] if device.get('notes') else '')
                for device in list(devices.values())[:4])
            log_line = (
                'Presence for %s: %s -> %s, note %r -> %r, reported %s (%d device(s), %d note(s))%s'
                % (self.uri or self.name or '?', self.old_presence_status, status,
                   self.old_presence_note, self.presence_note,
                   self.presence_timestamp or 'never', len(devices), note_count,
                   ' [%s]' % summary if summary else ''))
            if self.presenceLineWasJustLogged(log_line):
                return
            BlinkLogger().log_info(log_line)
        except Exception as e:
            BlinkLogger().log_error('Cannot log the presence update for %s: %s'
                                    % (self.uri or '?', e))

    @objc.python_method
    def presenceLineWasJustLogged(self, log_line):
        """True when this exact line was already written a moment ago.

        Deduplication is on the composed line rather than on the contact,
        because the duplicates come from different objects wrapping the same
        address: nothing on one of them knows that another already reported
        the transition. Two identical lines seconds apart carry no
        information the first one did not, while a real change alters the
        status, the note, the timestamp or the device summary and so lands
        under a different key.
        """
        cache = BlinkPresenceContact._logged_presence_lines
        interval = BlinkPresenceContact._presence_log_dedupe_interval
        now = time.monotonic()
        # Kept small: without this the map grows for the lifetime of the
        # application, one entry per distinct transition ever logged.
        for line, stamp in list(cache.items()):
            if now - stamp > interval:
                del cache[line]
        last = cache.get(log_line)
        cache[log_line] = now
        return last is not None and now - last <= interval

    @objc.python_method
    @run_in_thread('network-io')  # blocking urllib I/O, keep it off the reactor thread
    def _process_icon(self, icon_url):
        contact = self.contact
        if not contact:
            # Contact may have been destroyed before this function runs
            return

        icon_path = PresenceContactAvatar.path_for_contact(contact)
        if getattr(contact, 'updating_remote_icon', False):
            return

        contact.updating_remote_icon = True

        if not icon_url:
            # Don't remove icon, keep last used one around
            contact.updating_remote_icon = False
            return

        url, token, icon_hash = icon_url.partition('blink-icon')
        if token:
            # Fast path
            if contact.icon_info and contact.icon_info.etag == icon_hash:
                contact.updating_remote_icon = False
                return
        # Need to download
        headers = {'If-None-Match': contact.icon_info.etag} if contact.icon_info.etag and os.path.exists(icon_path) else {}
        req = urllib.request.Request(icon_url, headers=headers)
        try:
            BlinkLogger().log_debug('Getting icon for %s %s' % (self.uri, icon_url))
            response = urllib.request.urlopen(req, timeout=15)
            content = response.read()
            info = response.info()
            content_type = info.get('content-type')
            etag = info.get('etag')
        except (ConnectionLost, urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as e:
            if getattr(e, 'status', None) not in (304, 404):
                BlinkLogger().log_error('Failed to get icon for %s: %s' % (self.uri, str(e)))
            contact.updating_remote_icon = False
            return
        else:
            etag = etag or ''
            if etag.startswith('W/'):
                etag = etag[2:]
            etag = etag.replace('\"', '')

        if content_type == prescontent.PresenceContentDocument.content_type:
            try:
                pres_content = prescontent.PresenceContentDocument.parse(content)
                data = pres_content.data.value
                content = base64.b64decode(data)
            except Exception as e:
                BlinkLogger().log_error('Failed to decode the icon: %s' % str(e))
                contact.updating_remote_icon = False
                return

        # Check if the icon can be loaded in a NSImage
        try:
            icon = NSImage.alloc().initWithData_(NSData.alloc().initWithBytes_length_(content, len(content)))
        except Exception as e:
            BlinkLogger().log_error('Failed to process the icon for %s: %s' % (self.uri, str(e)))
            contact.updating_remote_icon = False
            return
        del icon
                
        with open(icon_path, 'wb') as f:
            f.write(content)

        BlinkLogger().log_info('Saved icon for %s with etag %s' % (self.uri, etag))

        contact.icon_info.url = icon_url
        contact.icon_info.etag = etag
        contact.save()
        contact.updating_remote_icon = False

    @objc.python_method
    @run_in_gui_thread
    def addToOrRemoveFromOnlineGroup(self):
        status = presence_status_for_contact(self)
        model = NSApp.delegate().contactsWindowController.model
        try:
            online_contact = next(online_contact for online_contact in model.online_contacts_group.contacts if online_contact.contact == self.contact)
        except StopIteration:
            if status is not None:
                online_contact = BlinkOnlineContact(self.contact)
                online_contact.clone_presence_state(other=self)
                model.online_contacts_group.contacts.append(online_contact)
                model.online_contacts_group.sortContacts()
                return model.online_contacts_group
        else:
            if status is None or not self.contact.presence.subscribe:
                model.online_contacts_group.contacts.remove(online_contact)
                online_contact.destroy()
                return model.online_contacts_group
            else:
                online_contact.clone_presence_state(other=self)
                return online_contact

        return None

    @objc.python_method
    def setPresenceNote(self):
        if self.presence_state['status']['busy']:
            wining_status = 'busy'
        elif self.presence_state['status']['available']:
            wining_status = 'available'
        elif self.presence_state['status']['away']:
            wining_status = 'away'
        else:
            wining_status = 'offline'

        presence_notes = []
        for device in list(self.presence_state['devices'].values()):
            if wining_status == 'busy' and device['status'] != 'busy':
                # only show busy notes
                continue

            if wining_status != 'offline' and device['status'] == 'offline':
                # skip notes from offline devices if winning status is not offline
                continue

            for note in device['notes']:
                if note.lower() == on_the_phone_activity['note'].lower():
                    note = on_the_phone_activity['localized_note']

                # The note is the note. The device's local clock used to be
                # glued onto the end of it, which made the contact's second
                # line read "Yes 17:09 (UTC+2)" -- two unrelated facts in one
                # string, neither of which can then be shown, compared or
                # translated on its own. The time lives on the contact as
                # presence_timestamp instead.
                presence_notes.append(note)

        local_times = []
        if not presence_notes:
            for device in list(self.presence_state['devices'].values()):
                if device['local_time'] is not None and device['local_time'] not in local_times:
                    local_times.append(device['local_time'])

        if presence_notes:
            if self.presence_note is None:
                self.presence_note = presence_notes[0]
            else:
                try:
                    index = presence_notes.index(self.presence_note)
                except ValueError:
                    self.presence_note = presence_notes[0]
                else:
                    try:
                        self.presence_note = presence_notes[index+1]
                    except IndexError:
                        self.presence_note = presence_notes[0]

            detail = self.presence_note if self.presence_note else '%s' % (self.uri or '')
        elif local_times:
            detail = '%s %s' % (self.uri, ",".join(local_times))
        else:
            # TODO: how to handle xmmp: uris?
            #uri = self.uri.replace(';xmpp', '') if self.uri_type is not None and self.uri_type.lower() == 'xmpp' and ';xmpp' in self.uri else self.uri
            detail_uri = '%s' % (self.uri or '')
            detail = detail_uri
            detail_pending = NSLocalizedString("Pending authorization", "Contact detail")
            if self.presence_state['pending_authorizations']:
                if self.detail == detail_uri:
                    detail = detail_pending
                elif self.detail == detail_pending:
                    detail = detail_uri
            else:
                detail = detail_uri

        presence_notes = []
        if detail != self.detail:
            self.detail = detail
            BlinkLogger().log_debug('%s detail has changed to %s' % (self.uri, detail))
            NotificationCenter().post_notification("BlinkContactPresenceHasChanged", sender=self)

    @objc.python_method
    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    @objc.python_method
    def _NH_SIPApplicationWillEnd(self, notification):
        self.pidfs_map = {}
        self.init_presence_state()
        self.application_will_end = True

    @objc.python_method
    def _NH_SystemDidWakeUpFromSleep(self, notification):
        #self.pidfs_map = {}
        #self.init_presence_state()
        pass
        #NotificationCenter().post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def _NH_CFGSettingsObjectDidChange(self, notification):
        if self.application_will_end:
            return
        if isinstance(notification.sender, Account) and 'presence.enabled' in notification.data.modified:
            if not notification.sender.presence.enabled:
                self.purge_pidfs_for_account(notification.sender.id)

    @objc.python_method
    def _NH_SIPAccountDidDeactivate(self, notification):
        if self.application_will_end:
            return
        self.purge_pidfs_for_account(notification.sender.id)

    @objc.python_method
    def _NH_BlinkPresenceFailed(self, notification):
        if self.application_will_end:
            return
        self.purge_pidfs_for_account(notification.sender)


class AllContactsBlinkGroupBlinkPresenceContact(BlinkPresenceContact):
    @objc.python_method
    @run_in_thread('addressbook')
    def update_presence(self, resources, account, full_state, other_contacts=[]):
        changed = self.handle_presence_resources(resources, account, full_state)

        if not changed:
            return

        self.reloadModelItem(self)

        #BlinkLogger().log_info('Presence state of %s: %s' % (self.uri, presence_status_for_contact(self)))

        for (contact, group) in other_contacts:
            contact.clone_presence_state(other=self)
            self.reloadModelItem(contact)

        online_group_changed = self.addToOrRemoveFromOnlineGroup()
        if online_group_changed:
            self.reloadModelItem(online_group_changed)
 

class BlinkOnlineContact(BlinkPresenceContact):
    pass


class HistoryBlinkContact(BlinkContact):
    """Contact representation for history drawer"""
    editable = False
    deletable = False
    session_ids = {}
    answering_machine_filenames = set()


class VoicemailBlinkContact(BlinkContact):
    editable = False
    deletable = False


class BonjourBlinkContact(BlinkContact):
    """Contact representation for a Bonjour contact"""
    editable = False
    deletable = False

    def __init__(self, uri, bonjour_neighbour, id, name=None):
        self.bonjour_neighbour = bonjour_neighbour
        self.id = id
        self.update_uri(uri)
        self.name = name or self.uri
        self.detail = self.uri
        self.presence_state = None
        if 'isfocus' in uri.parameters:
            self.avatar = DefaultMultiUserAvatar()
        else:
            self.avatar = DefaultUserAvatar()

    @objc.python_method
    def update_uri(self, uri):
        self.aor = uri
        self.uris = [ContactURI(uri=str(uri), type='sip')]
        self._set_username_and_domain()

    @objc.python_method
    def matchesURI(self, uri, exact_match=False):
        candidate = self.split_uri(uri)
        return (self.username, self.domain) == (candidate[0], candidate[1])

    @objc.python_method
    @run_in_gui_thread
    def destroy(self):
        self.bonjour_neighbour = None
        objc.super(BonjourBlinkContact, self).destroy()


class SearchResultContact(BlinkContact):
    """Contact representation for un-matched results in the search outline"""
    editable = False
    deletable = False


class LdapSearchResultContact(BlinkContact):
    """Contact representation for LDAP results in the search outline"""
    editable = False
    deletable = False


class SystemAddressBookBlinkContact(BlinkContact):
    """Contact representation for system Address Book entries"""
    editable = True
    deletable = False

    def __init__(self, ab_contact):
        self.id = ab_contact.uniqueId()
        self.name = self.__class__.format_person_name(ab_contact)
        self.organization = ab_contact.valueForProperty_(AddressBook.kABOrganizationProperty)
        self.job_title = ab_contact.valueForProperty_(AddressBook.kABJobTitleProperty)
        self.note = ab_contact.valueForProperty_(AddressBook.kABNoteProperty)

        if not self.name and self.organization:
            self.name = str(self.organization)

        addresses = []

        labelNames = {
            AddressBook.kABPhoneWorkLabel:   "work",
            AddressBook.kABPhoneWorkFAXLabel: "fax",
            AddressBook.kABPhoneHomeFAXLabel: "fax",
            AddressBook.kABPhoneHomeLabel:   "home",
            AddressBook.kABPhoneMainLabel:   "main",
            AddressBook.kABPhoneMobileLabel: "mobile",
            AddressBook.kABOtherLabel:       "other"
            }

        # get phone numbers from the Phone section
        value = ab_contact.valueForProperty_(AddressBook.kABPhoneProperty)
        if value:
            for n in range(value.count()):
                label = value.labelAtIndex_(n)
                uri = str(value.valueAtIndex_(n))
                if labelNames.get(label, None) != 'fax':
                    addresses.append((labelNames.get(label, label), sip_prefix_pattern.sub("", uri)))

        # get SIP addresses from the Email section
        value = ab_contact.valueForProperty_(AddressBook.kABEmailProperty)
        if value:
            for n in range(value.count()):
                label = value.labelAtIndex_(n)
                uri = str(value.valueAtIndex_(n))
                addresses.append(('sip', sip_prefix_pattern.sub("", uri)))

        # get XMPP addresses from the Jabber section
        value = ab_contact.valueForProperty_(AddressBook.kABJabberInstantProperty)
        if value:
            for n in range(value.count()):
                label = value.labelAtIndex_(n)
                uri = str(value.valueAtIndex_(n))
                addresses.append(('xmpp', sip_prefix_pattern.sub("", uri)))

        # get SIP addresses from the URLs section
        value = ab_contact.valueForProperty_(AddressBook.kABURLsProperty)
        if value:
            for n in range(value.count()):
                label = value.labelAtIndex_(n)
                uri = str(value.valueAtIndex_(n))
                if label == 'sip' or uri.startswith(("sip:", "sips:")):
                    addresses.append(('sip', sip_prefix_pattern.sub("", uri)))
                elif uri.startswith(("http:", "https:")):
                    addresses.append(('url', uri))

        uris = []
        for address_type, address in addresses:
            if not address:
                continue

            # strip everything that's not numbers from the URIs if they are not SIP URIs
            if address.startswith(("http:", "https:")):
                contact_uri = address
            elif "@" not in address:
                if address.startswith("sip:"):
                    address = address[4:]
                contact_uri = "+" if address[0] == "+" else ""
                contact_uri += "".join(c for c in address if c in "0123456789#*,")
            else:
                contact_uri = address
            uris.append(ContactURI(uri=contact_uri, type=address_type))

        self.uris = uris
        if self.uris:
            detail = '%s (%s)' % (self.uris[0].uri, self.uris[0].type)
            if not self.name:
                self.name = self.uris[0].uri
        else:
            detail = ''

        self.detail = detail
        image_data = ab_contact.imageData()
        if image_data:
            try:
                icon = NSImage.alloc().initWithData_(image_data)
                self.avatar = Avatar(icon)
            except Exception:
                self.avatar = DefaultUserAvatar()
        else:
            self.avatar = DefaultUserAvatar()
        self._set_username_and_domain()

    @objc.python_method
    @classmethod
    def format_person_name(cls, person):
        first = person.valueForProperty_(AddressBook.kABFirstNameProperty)
        last = person.valueForProperty_(AddressBook.kABLastNameProperty)
        middle = person.valueForProperty_(AddressBook.kABMiddleNameProperty)
        name = ""
        if first and last and middle:
            name += str(first) + " " + str(middle) + " " + str(last)
        elif first and last:
            name += str(first) + " " + str(last)
        elif last:
            name += str(last)
        elif first:
            name += str(first)
        return name


class BlinkGroupAttribute(object):
    def __init__(self, name):
        self.name = name

    def __get__(self, obj, objtype):
        if obj is None:
            return self
        if obj.group is None:
            return obj.__dict__.get(self.name, None)
        else:
            return getattr(obj.group, self.name)

    def __set__(self, obj, value):
        if obj.group is None:
            obj.__dict__[self.name] = value
        else:
            setattr(obj.group, self.name, value)


MESSAGES_GROUP_ID = '_messages'
# Favourites. The container is the software's, the membership is the user's --
# which is why it gets an identity like the rest of the automatic groups even
# though nothing about WHO is in it is automatic.
#
# Two ids: '_favorites' is what a new one is created with, 'favorites' is what
# every account created before the convention still carries. Both are accepted
# for as long as the second exists anywhere, which is forever on an account
# nobody migrates -- an id cannot be changed in place.
FAVORITES_GROUP_ID = '_favorites'
FAVORITES_GROUP_LEGACY_ID = 'favorites'
FAVORITES_GROUP_NAME = 'Favorites'
FAVORITES_GROUP_KIND = 'favorites'


def is_favorites_group(group):
    """Whether this addressbook group is Favourites.

    kind first -- the only identity that survives a rename and the one both
    clients agree on -- then either id, then the name. The same order every
    other group resolution uses here, and the reason renaming the group in the
    UI can no longer detach the star from the group the star sets.
    """
    if group is None:
        return False
    if str(getattr(group, 'kind', '') or '').strip().lower() == FAVORITES_GROUP_KIND:
        return True
    if getattr(group, 'id', None) in (FAVORITES_GROUP_ID, FAVORITES_GROUP_LEGACY_ID):
        return True
    return str(getattr(group, 'name', '') or '').strip().lower() == FAVORITES_GROUP_NAME.lower()


def favorites_group(create=False):
    """The Favourites group, created under the RESERVED id when asked for.

    Creation used to pin the legacy 'favorites' literal. It still resolves --
    every account made before the convention carries it, and an id cannot be
    changed in place -- but nothing new is written with it.
    """
    for group in AddressbookManager().get_groups():
        if is_favorites_group(group):
            return group
    if not create:
        return None
    group = Group(FAVORITES_GROUP_ID)
    group.name = FAVORITES_GROUP_NAME
    group.kind = FAVORITES_GROUP_KIND
    group.expanded = True
    group.position = None
    group.save()
    return group
# The Calls group: one contact per party we have had an audio call with,
# ordered by when that call happened. Same reserved-id idiom -- the id is the
# identity, the visible name is only a label, so renaming it in the UI cannot
# break anything. See docs/PSTN-CALLS-GROUP.md.
CALLS_GROUP_ID = '_calls'
# ...but the NAME is the real identity: the group is replicated through the
# XCAP addressbook that sylk-mobile also writes, and mobile identifies a group
# by its canonical Capitalized name. The id is the server's, not ours.
CALLS_GROUP_NAME = 'Calls'
# ...and the identity that survives even a rename: BlinkGroupExtension.kind,
# a SharedSetting in the group's XCAP attribute bag.
CALLS_GROUP_KIND = 'calls'
# The Tel group: the PSTN numbers among them. Same three identities in the same
# order of authority (kind, then name, then reserved id), and the same clock --
# a Tel row IS a number you called, so ordering it by anything but the last call
# puts the number you rang a minute ago below one from last year.
TEL_GROUP_ID = '_tel'
TEL_GROUP_NAME = 'Tel'
TEL_GROUP_KIND = 'tel'
CONFERENCE_GROUP_ID = '_conference'
CONFERENCE_GROUP_NAME = 'Conference'
CONFERENCE_GROUP_KIND = 'conference'
# How long to wait after an XCAP reload before creating anything. Long enough
# for AddressbookManager's own handler for the same notification to have run
# and for its transaction to have been pushed -- see _NH_XCAPManagerDidReloadData.
XCAP_SETTLE_DELAY = 15
# The Deleted group: conversations that have been removed but not purged.
# Every row in one of them is a tombstone (chat_messages.deleted = 1), so
# the history is still there, the downloaded files are still on disc, and
# the contact is one menu item away from having both back. Emptying the
# group is what finally deletes anything.
#
# A real address book group like Messages rather than a VirtualBlinkGroup:
# membership has to survive a restart, and it is the same kind of fact --
# where a conversation currently lives -- written by the same hand.
DELETED_GROUP_ID = '_deleted'


def own_account_keys():
    """The addresses of our SIP accounts, lower-cased, no scheme."""
    try:
        return set(str(account.id).lower() for account in AccountManager().get_accounts()
                   if account is not BonjourAccount())
    except Exception:
        return set()
# Anything with no message at all sorts as if it were sent at the epoch, so
# the whole no-history tail keeps the alphabetical order underneath.
NO_MESSAGES = datetime.datetime(1970, 1, 1)


class BlinkGroup(NSObject):
    """Basic Group representation in Blink UI"""
    deletable = True
    ignore_search = True
    add_contact_allowed = True
    remove_contact_allowed = True
    delete_contact_allowed = True

    name = BlinkGroupAttribute('name')

    def __new__(cls, *args, **kwargs):
        return cls.alloc().init()

    def __init__(self, name, group):
        self.contacts = []
        self.group = group
        self.name = name
        if self.isDeletedGroup():
            # Membership here means "removed", which is a fact about the
            # conversation and not a filing decision: it is set by a removal
            # and cleared by a restore. Dragging somebody in or out would
            # claim something that is not true and would be undone by the
            # next removal or restore anyway.
            self.deletable = False
            self.add_contact_allowed = False
            self.remove_contact_allowed = False
        if self.isMessagesGroup():
            # Not the user's group to keep or to edit the membership of.
            # It is a record of who they have messages with, written by
            # SMSWindowManager as messages arrive: putting somebody in it
            # by hand would state something untrue, taking somebody out
            # would be undone by their next message, and deleting it
            # would only mean it came back on the next sync. Renaming it
            # is left alone -- the name is the user's business, what is
            # in it is not.
            self.deletable = False
            self.add_contact_allowed = False
            self.remove_contact_allowed = False
        elif self.isCallsGroup() or self.isTelGroup() or self.isConferenceGroup():
            # The same for the other groups the software keeps: Calls and Tel
            # are the record of calls, Conference holds what is a room by its
            # address. Nobody is dragged or added into them, or out of them, by
            # hand (Blink Qt: is_managed_group).
            self.add_contact_allowed = False
            self.remove_contact_allowed = False

    def copyWithZone_(self, zone):
        return self

    @objc.python_method
    def isMessagesGroup(self):
        return getattr(self.group, 'id', None) == MESSAGES_GROUP_ID

    @objc.python_method
    def isFavoritesGroup(self):
        return is_favorites_group(self.group)

    @objc.python_method
    def isAppOrderedGroup(self):
        """Whether this group is ordered by something other than the name.

        Everything that re-sorts a group when a message or call lands asks
        this; what it is ordered by is sortMode().
        """
        return self.isSortable() and self.sortMode() != GROUP_SORT_NAME

    @objc.python_method
    def isSortable(self):
        """Whether the header offers a sort order. Groups with an order of
        their own (call history, Bonjour, requests, voicemail) do not."""
        return self.sortIdentity() is not None

    @objc.python_method
    def sortIdentity(self):
        """What the group's sort order is stored under: its id."""
        identity = getattr(self.group, 'id', None)
        return str(identity) if identity else None

    @objc.python_method
    def usesCallTimes(self):
        """Recent means the last call here, not the last message."""
        return self.isCallsGroup() or self.isTelGroup() or self.isConferenceGroup()

    @objc.python_method
    def defaultSortMode(self):
        # what each group did before it could be chosen
        if self.isMessagesGroup() or self.usesCallTimes():
            return GROUP_SORT_RECENT
        return GROUP_SORT_NAME

    @objc.python_method
    def sortMode(self):
        identity = self.sortIdentity()
        if identity is None:
            return GROUP_SORT_NAME
        return group_sort_modes().get(identity) or self.defaultSortMode()

    @objc.python_method
    def hasUnreadContacts(self):
        try:
            model = NSApp.delegate().contactsWindowController.model
            return any(model.unreadCountForContact(item) for item in self.contacts)
        except Exception:
            return False

    @objc.python_method
    def hasTimedContacts(self):
        try:
            return any(self.recentTimeForContact(item) for item in self.contacts)
        except Exception:
            return False

    @objc.python_method
    def availableSortModes(self):
        """The orders the header offers: none for what the group has nothing of."""
        if not self.isSortable():
            return []
        modes = [GROUP_SORT_NAME]
        if self.hasTimedContacts():
            modes.append(GROUP_SORT_RECENT)
        if self.hasUnreadContacts():
            modes.append(GROUP_SORT_UNREAD)
        return modes

    @objc.python_method
    def effectiveSortMode(self):
        """The order the group is shown in. A mode with nothing in the group
        to order by falls back: Unread with nothing unread is Recent, Recent
        with no message (or call) time is A-Z -- until there is something.
        The choice itself is kept (sortMode)."""
        mode = self.sortMode()
        if mode == GROUP_SORT_UNREAD and not self.hasUnreadContacts():
            mode = GROUP_SORT_RECENT
        if mode == GROUP_SORT_RECENT and not self.hasTimedContacts():
            mode = GROUP_SORT_NAME
        return mode

    @objc.python_method
    def setSortMode(self, mode):
        identity = self.sortIdentity()
        if identity is None or mode not in GROUP_SORT_MODES:
            return
        # the default is not stored, so a group left on it follows any change of default
        set_group_sort_mode(identity, None if mode == self.defaultSortMode() else mode)
        self.sortContacts()

    @objc.python_method
    def sortLabel(self):
        return {GROUP_SORT_NAME: NSLocalizedString("A\u2013Z", "Group sort order"),
                GROUP_SORT_RECENT: NSLocalizedString("Recent", "Group sort order"),
                GROUP_SORT_UNREAD: NSLocalizedString("Unread", "Group sort order")}[self.effectiveSortMode()]

    @objc.python_method
    def recentTimeForContact(self, item):
        # The last activity of either kind, in every group: a call is as
        # recent a contact as a message, so the Messages and Calls groups
        # show the same time against the same contact.
        call = self.lastCallTimeForContact(item)
        message = self.lastMessageTimeForContact(item)
        if call is None:
            return message
        if message is None:
            return call
        return max(call, message)

    @objc.python_method
    def isCallsGroup(self):
        # kind first: it is the only identity that survives a rename and that
        # both clients can agree on (BlinkGroupExtension.kind, carried in the
        # XCAP attribute bag). Name second, for every group created before the
        # attribute existed. The reserved id last, for a group Blink made
        # before any sync -- the replicated one has a server id, so matching
        # on that alone would miss it entirely.
        if str(getattr(self.group, 'kind', '') or '').strip().lower() == CALLS_GROUP_KIND:
            return True
        if str(getattr(self.group, 'name', '') or '').strip().lower() == CALLS_GROUP_NAME.lower():
            return True
        return getattr(self.group, 'id', None) == CALLS_GROUP_ID

    @objc.python_method
    def isTelGroup(self):
        # Same order of authority as isCallsGroup: kind survives a rename and
        # is what both clients agree on, the name covers a group created before
        # the attribute existed, and the reserved id covers one Blink made
        # before any sync.
        if str(getattr(self.group, 'kind', '') or '').strip().lower() == TEL_GROUP_KIND:
            return True
        if str(getattr(self.group, 'name', '') or '').strip().lower() == TEL_GROUP_NAME.lower():
            return True
        return getattr(self.group, 'id', None) == TEL_GROUP_ID

    @objc.python_method
    def isConferenceGroup(self):
        # as isTelGroup: kind, then name, then the reserved id
        if str(getattr(self.group, 'kind', '') or '').strip().lower() == CONFERENCE_GROUP_KIND:
            return True
        if str(getattr(self.group, 'name', '') or '').strip().lower() == CONFERENCE_GROUP_NAME.lower():
            return True
        return getattr(self.group, 'id', None) == CONFERENCE_GROUP_ID

    @objc.python_method
    def isDeletedGroup(self):
        return getattr(self.group, 'id', None) == DELETED_GROUP_ID

    @objc.python_method
    def sortContacts(self):
        # Passes relying on sort being stable: alphabetical first, then by
        # recency, then by unread count. Contacts that tie -- and the whole
        # tail with no time or no count -- keep the order of the pass before
        # instead of shuffling on every redraw. Recent is the newest of the
        # last call and the last message, in every group.
        mode = self.effectiveSortMode()
        self.contacts.sort(key=lambda item: str(getattr(item, 'name', '')).lower())
        if mode == GROUP_SORT_NAME:
            return
        self.contacts.sort(key=lambda item: self.recentTimeForContact(item) or NO_MESSAGES, reverse=True)
        if mode == GROUP_SORT_UNREAD:
            try:
                model = NSApp.delegate().contactsWindowController.model
            except Exception:
                return
            self.contacts.sort(key=lambda item: model.unreadCountForContact(item), reverse=True)

    @objc.python_method
    def lastCallTimeForContact(self, contact):
        """When this contact was last on a call, or None.

        The call equivalent of lastMessageTimeForContact, reading the manager's
        separate call map. recentTimeForContact merges the two.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
        except Exception:
            return None

        newest = None
        try:
            for uri in getattr(contact, 'uris', ()):
                # A number's calls are filed under the wire form the account
                # used, with that account's domain; the contact stores bare
                # E.164. Same expansion the conversation query uses, or the
                # Calls group shows a row with no time against it -- which is
                # exactly what a freshly filed PSTN contact did.
                for spelling in pstn_uri_spellings_for_accounts(str(uri.uri)):
                    stamp = manager.lastCallTimeForURI(spelling)
                    if stamp is not None and (newest is None or stamp > newest):
                        newest = stamp
        except Exception:
            return None
        return newest

    @objc.python_method
    def lastMessageTimeForContact(self, contact):
        """When this contact last exchanged a message, or None.

        Asked per contact rather than built as a group-wide dict. The dict
        was keyed by id(contact), and the model replaces its BlinkContact
        objects whenever the group changes -- so after any group edit every
        key was dead and the whole group silently fell back to alphabetical.
        id() is also reused by CPython once an object is freed, which makes
        it an actively unsafe key. The manager's own map is keyed by
        canonical URI and a lookup is O(1), so there is nothing to cache.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
        except Exception:
            return None

        newest = None
        try:
            identifier = getattr(contact, 'id', None)
            if identifier and '@' not in str(identifier):
                newest = manager.lastMessageTimeForURI(str(identifier))   # Bonjour: keyed by instance id
            for uri in getattr(contact, 'uris', ()):
                for spelling in pstn_uri_spellings_for_accounts(str(uri.uri)):
                    stamp = manager.lastMessageTimeForURI(spelling)
                    if stamp is not None and (newest is None or stamp > newest):
                        newest = stamp
        except Exception:
            return None
        return newest


    @objc.python_method
    def lastMessagePreviewForContact(self, contact):
        """The text of this contact's newest typed message, or None.

        Across all of the contact's addresses, the newest one wins -- the
        same fan-out lastMessageTimeForContact does.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
        except Exception:
            return None

        newest = None
        try:
            spellings = []
            identifier = getattr(contact, 'id', None)
            if identifier and '@' not in str(identifier):
                spellings.append(str(identifier))     # Bonjour: keyed by instance id
            for uri in getattr(contact, 'uris', ()):
                spellings.extend(pstn_uri_spellings_for_accounts(str(uri.uri)))
            for spelling in spellings:
                preview = manager.lastMessagePreviewForURI(spelling)
                if preview is not None and (newest is None or preview[0] > newest[0]):
                    newest = preview
        except Exception:
            return None
        return newest[1] if newest else None


class VirtualBlinkGroup(BlinkGroup):
    """ Base class for Virtual Groups managed by Blink """
    type = None    # To be defined by a subclass

    def __init__(self, name='', expanded=False):
        self.contacts = []
        self.group = None
        self.name = name
        self.init_expanded = expanded

    @objc.python_method
    def load_group(self):
        vgm = VirtualGroupsManager()
        try:
            group = vgm.get_group(self.type)
        except KeyError:
            group = VirtualGroup(id=self.type)
            group.name = self.name
            group.expanded = self.init_expanded
            group.position = None
            group.save()
        self.group = group


class BonjourBlinkGroup(VirtualBlinkGroup):
    """Group representation for Bonjour Neigborhood"""
    type = 'bonjour'
    deletable = False
    ignore_search = False

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = False

    @objc.python_method
    def isSortable(self):
        return False

    def __init__(self, name=NSLocalizedString("Bonjour Neighbours", "Group name label"), expanded=True):
        objc.super(BonjourBlinkGroup, self).__init__(name, expanded)
        self.not_filtered_contacts = [] # keep a list of all neighbours so that we can rebuild the contacts when the sip transport changes, by default TLS transport is preferred
        self.original_position = None
        # {instance id: time of the last message}. What makes a row here
        # survive its neighbour going away, and held on the group rather
        # than as a flag on each contact because the remove handler has to
        # answer the question for a contact it is about to throw away.
        self.conversation_keys = {}

    @objc.python_method
    def has_conversation(self, key):
        return bool(key) and key in self.conversation_keys

    @objc.python_method
    def note_conversation(self, key, timestamp=None):
        """Remember that this neighbour has been talked to.

        Called as messages are stored, so that a conversation started with
        somebody discovered a minute ago outlives them closing their laptop
        a minute later -- without it, the group would only learn about them
        at the next activation.
        """
        if not key:
            return
        self.conversation_keys[key] = str(timestamp or '') or self.conversation_keys.get(key, '')

    @objc.python_method
    @run_in_green_thread
    def load_offline_contacts(self):
        """Seed the group from the messages we have, before anyone answers.

        A neighbour is discovered or it is not, and until now that was the
        whole list -- so a conversation with somebody who had closed their
        laptop could not be opened, read, or even seen, though every message
        of it was still in the table. History is the store: these rows are
        rebuilt from it at each activation rather than kept anywhere, so
        there is nothing to keep in step and nothing to garbage-collect.
        The address book is deliberately not involved -- a contact there
        would sync to XCAP and come back for ever.

        Green, like loadLastMessageTimes and loadUnreadCounts and for the
        same reason: ChatHistory answers through block_on, an eventlib
        primitive that only works from a green thread. Called straight from
        the account-activated notification it raised "TwistedHub hub can
        only be instantiated once", the read returned nothing, and the group
        came up holding only whoever discovery had found -- which is exactly
        the symptom this method exists to fix.
        """
        try:
            conversations = ChatHistory().bonjour_conversations()
        except Exception as e:
            BlinkLogger().log_error('Cannot read the stored Bonjour conversations: %s' % e)
            return
        folded = self._foldUrnConversations(conversations)
        if folded:
            try:
                conversations = ChatHistory().bonjour_conversations()
            except Exception as e:
                BlinkLogger().log_error('Cannot re-read the Bonjour conversations: %s' % e)
                return
        self._applyOfflineContacts(conversations, folded)

    @objc.python_method
    def _foldUrnConversations(self, conversations):
        """Put rows filed under urn:uuid:X back with X, once.

        An instance id is a uuid4 URN on the wire and bare everywhere it is
        stored, and for a while one path filed it as it arrived. The result
        is two conversations with one neighbour: whichever spelling was
        used when the message came in. They are definitionally the same
        machine -- the URN adds no information -- so they are folded here
        rather than left for the user to drag one onto the other.

        Green thread, like the caller: the history answers through block_on.
        Returns the (source, target) pairs that actually moved.
        """
        from HistoryManager import ChatHistory, BONJOUR_LOCAL_URI
        from FileTransferCache import FileTransferCache
        from SMSWindowManager import bare_instance_id
        folded = []
        for entry in conversations:
            key = str(entry.get('remote_uri') or '')
            bare = bare_instance_id(key)
            if not bare or bare == key:
                continue
            try:
                moved = ChatHistory().move_conversation(BONJOUR_LOCAL_URI, key, bare)
                FileTransferCache().move_peer(BONJOUR_LOCAL_URI, key, bare)
            except Exception as e:
                BlinkLogger().log_error('Cannot fold %s into %s: %s' % (key, bare, e))
                continue
            folded.append((key, bare))
            BlinkLogger().log_info('Folded the Bonjour conversation %s into %s '
                                   '(%d message(s))' % (key, bare, moved))
        return folded

    @objc.python_method
    @run_in_gui_thread
    def _applyOfflineContacts(self, conversations, folded=()):
        """Put the restored conversations in the group, on the GUI thread.

        The read happens in a green thread because that is the only place
        the history answers; building contacts and redrawing the list is
        AppKit work. `known` is computed HERE rather than beside the query
        because discovery runs while the query does -- a neighbour found in
        between already has a row, and adding a second one for the same
        instance id would show the same person twice.
        """
        for source, target in folded or ():
            # The badge, the place in the conversation order and the account
            # last used are held in memory under the key that has just gone.
            try:
                from SMSWindowManager import SMSWindowManager
                SMSWindowManager().mergeConversations(source, target)
            except Exception as e:
                BlinkLogger().log_error('Cannot move the state of %s: %s' % (source, e))

        # A conversation with ourselves, filed before this machine stopped
        # taking its own advertisement for a neighbour. There is nobody
        # there to reopen it with.
        conversations = [entry for entry in conversations
                         if not is_own_bonjour_id(entry.get('remote_uri'))]
        for blink_contact in [c for c in self.contacts if is_own_bonjour_id(c.id)]:
            BlinkLogger().log_info('Dropping our own row %s from the Bonjour group'
                                   % blink_contact.id)
            self.contacts.remove(blink_contact)
            try:
                self.not_filtered_contacts.remove(blink_contact)
            except ValueError:
                pass

        known = set(blink_contact.id for blink_contact in self.contacts)
        self.conversation_keys = dict((entry['remote_uri'], entry.get('time') or '')
                                      for entry in conversations if entry.get('remote_uri'))
        added = 0
        for entry in conversations:
            key = entry['remote_uri']
            if not key or key in known:
                continue
            # Through bonjour_person_name: the name on the message was
            # written while they were on the network and carries the host
            # they were announced from, which the conversation header now
            # shows on its own line.
            blink_contact = BonjourBlinkContact(
                bonjour_offline_uri(key), None, key,
                name=bonjour_display_name(key, entry.get('display_name'))
                     or entry.get('last_uri') or key)
            # No presence state at all rather than 'offline': ContactCell
            # draws nothing for a Bonjour contact whose state is None, and
            # a white "offline" bar would claim we had asked and been told.
            blink_contact.presence_state = None
            blink_contact.detail = bonjour_offline_detail()
            self.contacts.append(blink_contact)
            added += 1
            # One line each rather than a count: which neighbours came back
            # and under which id is the thing worth being able to check
            # against the table, and a total says none of it.
            BlinkLogger().log_info('Bonjour history contact %s: %s, last message %s'
                                   % (key, blink_contact.name,
                                      (entry.get('time') or 'unknown')[:19]))

        if added:
            BlinkLogger().log_info('Bonjour: %d conversation(s) restored from history, '
                                   '%d neighbour(s) already discovered' % (added, len(known)))
            self.sortContacts()
            # Announced here, not by the caller: the activation notification
            # has long since been posted by the time this runs.
            NotificationCenter().post_notification("BlinkContactsHaveChanged", sender=self)
        else:
            BlinkLogger().log_info('Bonjour: no stored conversations to restore '
                                   '(%d neighbour(s) discovered)' % len(known))


class NoBlinkGroup(VirtualBlinkGroup):
    type = 'no_group'
    deletable = False
    ignore_search = True

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = True

    def __init__(self, name=NSLocalizedString("No Group", "Group name label"), expanded=False):
        objc.super(NoBlinkGroup, self).__init__(name, expanded)


class PendingWatchersGroup(VirtualBlinkGroup):
    type = 'pending_watchers'
    deletable = False
    ignore_search = True

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = False

    @objc.python_method
    def isSortable(self):
        return False

    def __init__(self, name=NSLocalizedString("New Contact Requests", "Group name label"), expanded=True):
        objc.super(PendingWatchersGroup, self).__init__(name, expanded)


class BlockedGroup(VirtualBlinkGroup):
    type = 'blocked_contacts'
    deletable = False
    ignore_search = True

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = False

    def __init__(self, name=NSLocalizedString("Blocked Contacts", "Group name label"), expanded=False):
        objc.super(BlockedGroup, self).__init__(name, expanded)


class OnlineGroup(VirtualBlinkGroup):
    type = 'online_contacts'
    deletable = False
    ignore_search = True

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = True

    def __init__(self, name=NSLocalizedString("Online Contacts", "Group name label"), expanded=True):
        objc.super(OnlineGroup, self).__init__(name, expanded)


class UnreadGroupState(object):
    """What a BlinkGroup keeps in its addressbook or virtual group, for the
    Unread group: in memory only, it is never stored nor synced."""
    id = '_unread'
    kind = None
    position = None
    expanded = True

    def __init__(self, name):
        self.name = name

    def save(self):
        pass


class UnreadBlinkGroup(VirtualBlinkGroup):
    """The contacts with unread messages, at the top of the contact list while
    there are any. A view on the other groups, made and filled by the model
    (ContactListModel.updateUnreadRows): on this device only, nothing is moved
    to it or deleted from it. It is not in groupsList, only on display
    (visibleGroupsList), so it has no position and is never searched."""
    type = 'unread'
    deletable = False
    ignore_search = True

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = True

    # the messages waiting in the conversations of its rows
    unread_total = 0

    def __init__(self, name=NSLocalizedString("Unread", "Group name label")):
        self.contacts = []
        self.group = UnreadGroupState(name)

    @objc.python_method
    def isSortable(self):
        return False

    @objc.python_method
    def defaultSortMode(self):
        return GROUP_SORT_RECENT

    @objc.python_method
    def sortMode(self):
        return GROUP_SORT_RECENT


class AllContactsBlinkGroup(VirtualBlinkGroup):
    """Group representation for all contacts"""
    type = 'all_contacts'
    deletable = False
    ignore_search = False

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = True

    def __init__(self, name=NSLocalizedString("All Contacts", "Group name label"), expanded=True):
        objc.super(AllContactsBlinkGroup, self).__init__(name, expanded)


class HistoryBlinkGroup(VirtualBlinkGroup):
    """Group representation for missed, incoming and outgoing calls dynamic groups"""
    type = None    # To be defined by a subclass
    deletable = False
    ignore_search = True
    days = None

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = False
    last_results = []

    @objc.python_method
    def isSortable(self):
        return False

    def __init__(self, name, expanded=False):
        objc.super(HistoryBlinkGroup, self).__init__(name, expanded)
        # contacts are not yet loaded when building this group so we cannot lookup contacts just yet
        self.timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(6.0, self, "firstLoadTimer:", None, False)
        NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSRunLoopCommonModes)
        NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer, NSEventTrackingRunLoopMode)
        self.after_date=None

    def firstLoadTimer_(self, timer):
        self.load_contacts()
        if self.timer and self.timer.isValid():
            self.timer.invalidate()
            self.timer = None

    @objc.python_method
    def setInitialPeriod(self, days):
        self.days = days
        after_date=datetime.datetime.now()-datetime.timedelta(days=days)
        self.after_date=after_date.strftime("%Y-%m-%d")

    @objc.python_method
    def setPeriod_(self, days):
        self.days = days
        after_date=datetime.datetime.now()-datetime.timedelta(days=days)
        self.after_date=after_date.strftime("%Y-%m-%d")
        results = self.get_history_entries()
        self.refresh_contacts(results)

    @objc.python_method
    def sortContacts(self):
        self.contacts.sort(key=lambda item: getattr(item, 'start_time'), reverse=True)

    @objc.python_method
    @run_in_green_thread
    def load_contacts(self, force_reload=False):
        if self.days is None:
            return
        results = self.get_history_entries()
        if self.last_results != results or force_reload:
            self.last_results = results
            self.refresh_contacts(results)

    @objc.python_method
    @run_in_gui_thread
    def refresh_contacts(self, results):
        
        must_refresh = False

        for result in results:
            if result is None or result.remote_uri is None:
                continue

            if self.type == 'missed' and result.status != 'missed':
                continue

            if self.type == 'outgoing' and result.direction != 'outgoing':
                continue

            if self.type == 'incoming' and result.direction != 'incoming':
                continue

            try:
                blink_contact = next(c for c in self.contacts if result.remote_uri == c.uri)
            except StopIteration:
                must_refresh = True
                target_uri, name, full_uri, fancy_uri = sipuri_components_from_string(result.remote_uri)

                getFirstContactMatchingURI = NSApp.delegate().contactsWindowController.getFirstContactMatchingURI
                contact = getFirstContactMatchingURI(target_uri)

                if contact:
                    name = contact.name
                    icon = contact.avatar.icon
                else:
                    icon = None

                name = NSLocalizedString("Anonymous", "Contact detail") if is_anonymous(target_uri) else name
                #print('--- adding %s history contact %s with uri = %s and status %s' % (self.type, name, result.remote_uri, result.duration))
                blink_contact = HistoryBlinkContact(result.remote_uri, icon=icon, name=name, start_time=result.start_time)
                blink_contact.answering_machine_filenames = set()

                if len(result.am_filename):
                    blink_contact.answering_machine_filenames.add(result.am_filename)

                if self.type == "missed":
                    blink_contact.detail = NSLocalizedString("Missed call", "Contact detail") + " " + format_date(utc_to_local(result.start_time))
                elif self.type == "incoming":
                    blink_contact.detail = NSLocalizedString("Incoming call", "Contact detail")  + " " + format_date(utc_to_local(result.start_time))
                elif self.type == "outgoing":
                    blink_contact.detail = NSLocalizedString("Outgoing call", "Contact detail") + " " + format_date(utc_to_local(result.start_time))

                blink_contact.contact = contact
                self.contacts.append(blink_contact)
                must_refresh = True

            else:
                if len(result.am_filename):
                    blink_contact.answering_machine_filenames.add(result.am_filename)

                if self.type == "missed":
                    detail = NSLocalizedString("Missed call", "Contact detail") + " " + format_date(utc_to_local(result.start_time))
                elif self.type == "incoming":
                    detail = NSLocalizedString("Incoming call", "Contact detail")  + " " + format_date(utc_to_local(result.start_time))
                elif self.type == "outgoing":
                    detail = NSLocalizedString("Outgoing call", "Contact detail") + " " + format_date(utc_to_local(result.start_time))
                    
                if result.start_time > blink_contact.start_time:
                    must_refresh = True
                    print('Update Blink history %s contact %s detail: %s' % (self.type, blink_contact.uri, detail))
                    blink_contact.start_time = result.start_time

        if must_refresh:
            self.sortContacts()
            NotificationCenter().post_notification("BlinkContactsHaveChanged", sender=self)


class MissedCallsBlinkGroup(HistoryBlinkGroup):
    type = 'missed'

    def __init__(self, name=NSLocalizedString("Missed Calls", "Group name label")):
        objc.super(MissedCallsBlinkGroup, self).__init__(name, expanded=True)

    @objc.python_method
    def get_history_entries(self):
        return SessionHistory().get_entries(hidden=0, after_date=self.after_date, count=50)


class OutgoingCallsBlinkGroup(HistoryBlinkGroup):
    type = 'outgoing'

    def __init__(self, name=NSLocalizedString("Outgoing Calls", "Group name label")):
        objc.super(OutgoingCallsBlinkGroup, self).__init__(name, expanded=True)

    @objc.python_method
    def get_history_entries(self):
        return SessionHistory().get_entries(direction='outgoing', remote_focus="0", hidden=0, after_date=self.after_date, count=50)


class IncomingCallsBlinkGroup(HistoryBlinkGroup):
    type = 'incoming'

    def __init__(self, name=NSLocalizedString("Incoming Calls", "Group name label")):
        objc.super(IncomingCallsBlinkGroup, self).__init__(name, expanded=True)

    @objc.python_method
    def get_history_entries(self):
        return SessionHistory().get_entries(direction='incoming', status='completed', remote_focus="0", hidden=0, after_date=self.after_date, count=50)


class VoicemailBlinkGroup(VirtualBlinkGroup):
    type = 'voicemail'

    deletable = False
    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = False

    original_position = None

    @objc.python_method
    def isSortable(self):
        return False

    def __init__(self, name=NSLocalizedString("Voicemail", "Group name label")):
        objc.super(VoicemailBlinkGroup, self).__init__(name, expanded=True)

    @property
    def groupsList(self):
        return NSApp.delegate().contactsWindowController.model.groupsList

    @objc.python_method
    def saveGroupPosition(self):
        NSApp.delegate().contactsWindowController.model.saveGroupPosition()

    @objc.python_method
    def load_contacts(self):
        all_messages = 0
        for blink_contact in self.contacts:
            self.contacts.remove(blink_contact)
            blink_contact.destroy()
        self.contacts = []
        icon = NSImage.imageNamed_("voicemail")
        icon_red = NSImage.imageNamed_("voicemail-red")
        for account in (account for account in AccountManager().iter_accounts() if not isinstance(account, BonjourAccount) and account.enabled and account.message_summary.enabled):

            mwi_data = MWIData.get(account.id)

            if mwi_data is not None:
                new_messages = mwi_data.get('new_messages')
                old_messages = mwi_data.get('messages_waiting')
                if new_messages or old_messages:
                    blink_contact = VoicemailBlinkContact(account.voicemail_uri, name=account.id)
                    self.contacts.append(blink_contact)

                if new_messages:
                    all_messages += mwi_data.get('new_messages')
                    blink_contact.detail = NSLocalizedString("%d new messages" % new_messages, "Contact detail")
                    blink_contact.avatar = PresenceContactAvatar(icon_red)
                elif old_messages:
                    all_messages += mwi_data.get('new_messages')
                    blink_contact.detail = NSLocalizedString("%d old messages" % old_messages, "Contact detail")
                    blink_contact.avatar = PresenceContactAvatar(icon)

        if all_messages:
            self.moveOnTop()
            i = 0
            while i < all_messages:
                NSApp.delegate().noteMissedCall()
                i += 1
        else:
            self.restorePosition()

        self.sortContacts()
        NotificationCenter().post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def moveOnTop(self):
        self.original_position = self.groupsList.index(self)
        self.groupsList.remove(self)
        self.groupsList.insert(0, self)
        self.saveGroupPosition()

    @objc.python_method
    def restorePosition(self):
        if self.original_position is not None:
            try:
                self.groupsList.remove(self)
                self.groupsList.insert(self.original_position, self)
                self.original_position = None
                self.saveGroupPosition()
            except ValueError:
                pass


class AddressBookBlinkGroup(VirtualBlinkGroup):
    """Address Book Group representation in Blink UI"""
    type = 'addressbook'
    deletable = False
    ignore_search = False

    add_contact_allowed = False
    remove_contact_allowed = False
    delete_contact_allowed = False

    def __init__(self, name=NSLocalizedString("Address Book", "Group name label")):
        objc.super(AddressBookBlinkGroup, self).__init__(name, expanded=False)

    @objc.python_method
    @run_in_thread('addressbook')
    @allocate_autorelease_pool
    def loadAddressBook(self, changedRecords=None):
        nc = NotificationCenter()
        updatedRecords = []
        deletedRecords = []
        insertedRecords = []
        book = AddressBook.ABAddressBook.sharedAddressBook()
        logger = BlinkLogger()

        if changedRecords:
            try:
                updatedRecords = changedRecords['ABUpdatedRecords']
            except KeyError:
               pass

            try:
                deletedRecords = changedRecords['ABDeletedRecords']
            except KeyError:
                pass

            try:
                insertedRecords = changedRecords['ABInsertedRecords']
            except KeyError:
                pass

            # deleted
            if deletedRecords:
                for blink_contact in self.contacts:
                    for record in deletedRecords:
                        if blink_contact.id == record:
                            logger.log_debug('Deleted System Address Book contact %s' % blink_contact.name)
                            self.contacts.remove(blink_contact)
                            blink_contact.destroy()
            # inserted
            for record in insertedRecords:
                ab_contact = book.recordForUniqueId_(record)
                if type(ab_contact) != AddressBook.ABPerson:
                    continue

                blink_contact = SystemAddressBookBlinkContact(ab_contact)
                if blink_contact.uris:
                    logger.log_debug('Loaded System Address Book contact %s' % blink_contact.name)
                    self.contacts.append(blink_contact)
                else:
                    blink_contact.destroy()

            # updated
            if updatedRecords:
                for blink_contact in self.contacts:
                    for record in updatedRecords:
                        if blink_contact.id != record:
                            continue

                        ab_contact = book.recordForUniqueId_(record)

                        if type(ab_contact) != AddressBook.ABPerson:
                            continue

                        self.contacts.remove(blink_contact)
                        blink_contact.destroy()

                        blink_contact = SystemAddressBookBlinkContact(ab_contact)
                        if blink_contact.uris:
                            logger.log_debug('Reloaded System Address Book contact %s' % blink_contact.name)
                            self.contacts.append(blink_contact)
                        else:
                            logger.log_debug('Deleted System Address Book contact %s' % blink_contact.name)
                            blink_contact.destroy()

        else:
            BlinkLogger().log_debug('Loading Contacts from System Address Book')
            for blink_contact in self.contacts:
                self.contacts.remove(blink_contact)
                blink_contact.destroy()

            if book is None:
                BlinkLogger().log_info('Could not load OS Address Book')
                nc.post_notification("BlinkContactsHaveChanged", sender=self)
                return
            else:
                BlinkLogger().log_info('Loaded OS Address Book')

            for i, ab_contact in enumerate(book.people()):
                if i % 10  == 0:
                    time.sleep(0.01)
                try:
                    blink_contact = SystemAddressBookBlinkContact(ab_contact)
                except AttributeError:
                    continue
   
                if blink_contact.uris:
                    self.contacts.append(blink_contact)
                else:
                    blink_contact.destroy()
            BlinkLogger().log_debug('System Address Book Contacts loaded')

        self.sortContacts()
        nc.post_notification("BlinkContactsHaveChanged", sender=self)


class CustomListModel(NSObject):
    """Contacts List Model behaviour, display and drag an drop actions"""
    groupsList = []
    drop_on_contact_index = None
    # A drop waiting for the run loop to come back round, as
    # (table, account, item, filenames). One at a time: the preview it
    # opens is modal, so a second drop cannot land before the first has
    # been dealt with.
    _pending_drop = None
    # What the last logged file-drag highlight was, as
    # (drag sequence, row, highlighted, reason). See logFileDragHighlight:
    # validateDrop is asked over and over while the pointer moves, and only
    # the changes are worth a line.
    _drag_highlight = None
    # The Unread group, in the model that has one (ContactListModel)
    unread_group = None

    @property
    def sessionControllersManager(self):
        return NSApp.delegate().contactsWindowController.sessionControllersManager

    @property
    def visibleGroupsList(self):
        # The groups the outline view must display. By default everything in
        # groupsList; ContactListModel narrows it down when the Bonjour account
        # is selected. Only the display is affected, groupsList stays complete.
        return self.groupsList

    @property
    def allGroupsList(self):
        # groupsList and the Unread group: every group that can have rows to redraw
        if self.unread_group is not None and self.unread_group.contacts:
            return [self.unread_group] + list(self.groupsList)
        return self.groupsList

    @property
    def groupsListOffset(self):
        # How many groups are displayed above the first one of groupsList
        groups = self.visibleGroupsList
        return 1 if self.unread_group is not None and len(groups) > 0 and groups[0] is self.unread_group else 0

    @objc.python_method
    def listedRow(self, item):
        """The row to act on for a row on display (ContactListModel.listedRow)."""
        return item

    # A contact filed under Deleted is shown there and nowhere else, the way
    # Sylk Mobile's Deleted folder takes a contact out of every other list.
    # Its other group memberships are untouched -- hidden here, at display
    # time, so a restore puts it back exactly where it was. Calls and Tel
    # rows carry no address book contact, so they are matched by address.
    _deleted_contact_ids = frozenset()
    _deleted_uri_keys = frozenset()
    _displayed_contacts = None

    @objc.python_method
    def _canonical_contact_uri(self, raw_uri):
        """user@host, lower-cased, with the scheme and parameters gone.

        The same normalisation SMSWindowManager files conversations under,
        so that "SIP:Alice@Example.com;transport=tls" and "alice@example.com"
        are recognised as the one address they are.
        """
        if raw_uri is None:
            return ''
        text = str(raw_uri).strip()
        # a display-name form first, or the scheme inside the brackets
        # survives the strip below and nothing matches
        if '<' in text and '>' in text and text.index('<') < text.index('>'):
            text = text[text.index('<') + 1:text.index('>')].strip()
        lowered = text.lower()
        for scheme in ('sips:', 'sip:'):
            if lowered.startswith(scheme):
                text = text[len(scheme):]
                break
        text = text.split(';')[0].split('?')[0]
        return text.strip().lower()

    @objc.python_method
    def refreshDeletedMembership(self):
        ids = set()
        keys = set()
        try:
            group = next((g for g in AddressbookManager().get_groups() if g.id == DELETED_GROUP_ID), None)
            if group is not None:
                for contact in group.contacts:
                    ids.add(contact.id)
                    for uri in contact.uris:
                        key = self._canonical_contact_uri(uri.uri)
                        if key:
                            keys.add(key)
        except Exception as e:
            BlinkLogger().log_error('Cannot read the Deleted group: %s' % e)
        self._deleted_contact_ids = frozenset(ids)
        self._deleted_uri_keys = frozenset(keys)
        self._displayed_contacts = {}

    @objc.python_method
    def isHiddenAsDeleted(self, item):
        contact = getattr(item, 'contact', None)
        contact_id = getattr(contact, 'id', None)
        if contact_id is not None and isinstance(contact_id, str):
            return contact_id in self._deleted_contact_ids
        if isinstance(item, HistoryBlinkContact) and self._deleted_uri_keys:
            return self._canonical_contact_uri(getattr(item, 'uri', '')) in self._deleted_uri_keys
        return False

    @objc.python_method
    def displayedContacts(self, group, recompute=False):
        """The rows of a group as the list shows them."""
        if getattr(group, 'isDeletedGroup', None) and group.isDeletedGroup():
            return group.contacts
        if self._displayed_contacts is None:
            self._displayed_contacts = {}
        key = id(group)
        if recompute or key not in self._displayed_contacts:
            self._displayed_contacts[key] = [c for c in group.contacts
                                             if not self.isHiddenAsDeleted(c)]
        return self._displayed_contacts[key]

    # data source methods
    def outlineView_numberOfChildrenOfItem_(self, outline, item):
        try:
            if item is None:
                # Every reloadData starts here: re-read who is in Deleted.
                self.refreshDeletedMembership()
                return len(self.visibleGroupsList)
            elif isinstance(item, BlinkGroup):
                if self._displayed_contacts is None:
                    self.refreshDeletedMembership()
                return len(self.displayedContacts(item, recompute=True))
            else:
                return 0
        except Exception:
            log_gui_exception('the contact list row count (%s)' % type(item).__name__)
            return 0

    def outlineView_shouldEditTableColumn_item_(self, outline, column, item):
        return isinstance(item, BlinkGroup) and not isinstance(item, UnreadBlinkGroup)

    def outlineView_isItemExpandable_(self, outline, item):
        return item is None or isinstance(item, BlinkGroup)

    def outlineView_objectValueForTableColumn_byItem_(self, outline, column, item):
        try:
            if item is None:
                return None
            # The first line of a row, and the last place a contact's real
            # name exists before it is drawn. Groups keep their names: a
            # group is not a person.
            if isinstance(item, BlinkContact):
                from ContactMangler import mangled_name
                return mangled_name(item.name, uri=getattr(item, 'uri', None))
            if isinstance(item, BlinkGroup) and item.isMessagesGroup():
                # the rows as shown: a contact hidden as deleted is not counted
                total = sum(self.unreadCountForContact(row) for row in self.displayedContacts(item))
                return '%s (%d)' % (item.name, total) if total else item.name
            if isinstance(item, UnreadBlinkGroup):
                return '%s (%d)' % (item.name, item.unread_total) if item.unread_total else item.name
            return item.name
        except Exception:
            log_gui_exception('the contact list data source (%s)' % type(item).__name__)
            return None

    def outlineView_setObjectValue_forTableColumn_byItem_(self, outline, object, column, item):
        if isinstance(item, BlinkGroup) and item.isMessagesGroup() and object:
            # the editor started from the title, which carries the unread total
            object = re.sub(r' \(\d+\)$', '', str(object))
        if isinstance(item, BlinkGroup) and object != item.name:
            item.group.name = object
            item.group.save()

    def outlineView_itemForPersistentObject_(self, outline, object):
        try:
            return next((group for group in self.visibleGroupsList if group.name == object))
        except StopIteration:
            return None

    def outlineView_persistentObjectForItem_(self, outline, item):
        return item and item.name

    def outlineView_child_ofItem_(self, outline, index, item):
        if item is None:
            try:
                return self.visibleGroupsList[index]
            except IndexError:
                return None
        elif isinstance(item, BlinkGroup):
            try:
                return self.displayedContacts(item)[index]
            except IndexError:
                pass
        return None

    def outlineView_heightOfRowByItem_(self, outline, item):
        return 22 if isinstance(item, BlinkGroup) else 44

    # delegate methods
    def outlineView_selectionIndexesForProposedSelection_(self, outline, proposed):
        # A multiple selection (shift-click, shift-arrow) is confined to the
        # contacts of one group: the group of the row the selection started
        # from. Rows outside that group, and group rows themselves, are
        # dropped, so a shift-click past the end of the group selects up to
        # its last contact and a click in another group adds nothing.
        if proposed.count() <= 1:
            return proposed
        anchor = NSNotFound
        current = outline.selectedRowIndexes()
        index = current.firstIndex()
        while index != NSNotFound:
            if proposed.containsIndex_(index):
                anchor = index
                break
            index = current.indexGreaterThanIndex_(index)
        if anchor == NSNotFound:
            anchor = proposed.firstIndex()
        anchor_item = outline.itemAtRow_(anchor)
        if not isinstance(anchor_item, BlinkContact):
            return NSIndexSet.indexSetWithIndex_(anchor)
        parent = outline.parentForItem_(anchor_item)
        result = NSMutableIndexSet.indexSet()
        index = proposed.firstIndex()
        while index != NSNotFound:
            item = outline.itemAtRow_(index)
            if isinstance(item, BlinkContact) and outline.parentForItem_(item) == parent:
                result.addIndex_(index)
            index = proposed.indexGreaterThanIndex_(index)
        return result

    def outlineView_isGroupItem_(self, outline, item):
        return isinstance(item, BlinkGroup)

    @objc.python_method
    def unreadCountForContact(self, contact):
        """Unread messages for a contact, summed over all of its URIs.

        A contact can hold several addresses and the counter is keyed by
        canonical URI, so the badge has to fan out the same way history
        replay does when it loads a conversation.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
        except Exception:
            return 0

        total = 0
        try:
            identifier = getattr(contact, 'id', None)
            if identifier and '@' not in str(identifier):
                # Bonjour contacts are keyed by instance id, not URI
                total += manager.unreadCountForURI(str(identifier))
            for uri in getattr(contact, 'uris', ()):
                total += manager.unreadCountForURI(str(uri.uri))
        except Exception:
            return 0
        return total

    @objc.python_method
    def composingForContact(self, contact):
        """Is anyone typing at this contact right now?

        Fans out over the contact's addresses the same way the unread
        badge does: the state is keyed by canonical URI and one contact
        can hold several.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
        except Exception:
            return False

        try:
            identifier = getattr(contact, 'id', None)
            if identifier and '@' not in str(identifier):
                # Bonjour contacts are keyed by instance id, not URI
                if manager.isComposingForURI(str(identifier)):
                    return True
            for uri in getattr(contact, 'uris', ()):
                if manager.isComposingForURI(str(uri.uri)):
                    return True
        except Exception:
            return False
        return False

    @objc.python_method
    def sharingLocationForContact(self, contact):
        """Is anyone sharing their location with this contact's rows?

        Fans out over the contact's addresses exactly as the typing
        indicator and the unread badge do: the state is keyed by
        canonical URI and one contact can hold several.
        """
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
        except Exception:
            return False

        try:
            identifier = getattr(contact, 'id', None)
            if identifier and '@' not in str(identifier):
                # Bonjour contacts are keyed by instance id, not URI
                if manager.isSharingLocationForURI(str(identifier)):
                    return True
            for uri in getattr(contact, 'uris', ()):
                if manager.isSharingLocationForURI(str(uri.uri)):
                    return True
        except Exception:
            return False
        return False

    @objc.python_method
    @run_in_gui_thread
    def _NH_BlinkLocationSharingStateChanged(self, notification):
        """Redraw the row of whoever started or stopped sharing.

        Same reasoning as the typing handler: one row, never reloadData().
        """
        key = getattr(notification.data, 'key', None)
        sharing = bool(getattr(notification.data, 'sharing', False))
        names = self._reloadRowsForKey(key)
        BlinkLogger().log_info('Location sharing: indicator %s for %s, %d contact row(s) updated%s'
                               % ('on' if sharing else 'off', key, len(names),
                                  ': %s' % ', '.join(names) if names else ''))

    @objc.python_method
    @run_in_gui_thread
    def _NH_BlinkComposingStateChanged(self, notification):
        """Redraw the row of whoever started or stopped typing.

        Same reasoning as the unread handler: one row, never reloadData().
        """
        key = getattr(notification.data, 'key', None)
        composing = bool(getattr(notification.data, 'composing', False))
        names = self._reloadRowsForKey(key)
        # log_info rather than log_debug: this is the last hop before the
        # row draws, so it is the line that says whether an indication that
        # arrived on the wire actually reached a contact. Nought rows is
        # the failure worth naming -- it means the address on the wire and
        # the addresses on the contacts do not reduce to the same key, and
        # the indicator could then only ever be invisible.
        BlinkLogger().log_info('Is-Composing: typing indicator %s for %s, %d contact row(s) updated%s'
                               % ('on' if composing else 'off', key, len(names),
                                  ': %s' % ', '.join(names) if names else ''))

    @objc.python_method
    def _reloadRowsForKey(self, key):
        """Redraw every row that stands for this address.

        Returns the names of the rows it redrew -- the caller logs them,
        and a name is what makes that line readable next to a URI.
        """
        outline = getattr(self, 'contactOutline', None)
        if not key or outline is None:
            return []
        names = []
        for group in self.allGroupsList:
            for contact in getattr(group, 'contacts', ()):
                if self._contactMatchesKey(contact, key):
                    outline.reloadItem_reloadChildren_(contact, False)
                    names.append(str(getattr(contact, 'name', '') or getattr(contact, 'uri', '')))
        return names

    @objc.python_method
    @run_in_gui_thread
    def _NH_BlinkUnreadMessageCountChanged(self, notification):
        """Redraw only the rows for the contact whose count changed.

        Never reloadData(): the contact list is long and reloading it
        collapses the scroll position under the user.
        """
        self._reloadRowsForKey(getattr(notification.data, 'key', None))
        # new rows of the Unread group show at once, read ones go a moment later
        self.updateUnreadRows()
        self.scheduleUnreadUpdate()
        # Unread-ordered groups move; any group's header may gain or lose
        # the Unread choice
        self.resortGroups(lambda group: group.isSortable())
        # the total after the Messages group's name
        outline = getattr(self, 'contactOutline', None)
        if outline is not None:
            for group in getattr(self, 'groupsList', ()):
                if isinstance(group, BlinkGroup) and group.isMessagesGroup():
                    outline.reloadItem_reloadChildren_(group, False)

    @objc.python_method
    @run_in_gui_thread
    def _NH_BlinkConversationOrderChanged(self, notification):
        """Float the conversation that just moved back to the top.

        Only the groups this app orders itself are touched -- Messages by its
        last message, Calls by its last call -- and the user's selection is
        put back afterwards: without that, a message arriving while they
        read a conversation would slide a different row under the selection
        and switch the pane out from under them.
        """
        key = getattr(notification.data, 'key', None)
        if key is None:
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        # every group that can show a sort control: one left on A-Z keeps its
        # order, but its header may now have something else to offer
        self.resortGroups(lambda group: group.isSortable() or isinstance(group, UnreadBlinkGroup))

    @objc.python_method
    def resortGroups(self, which):
        """Re-sort the groups `which` picks, redrawing only those whose order
        changed and putting the user's selection back on the same row."""
        outline = getattr(self, 'contactOutline', None)
        selected = None
        if outline is not None:
            row = outline.selectedRow()
            if row >= 0:
                selected = outline.itemAtRow_(row)

        for group in self.allGroupsList:
            if not isinstance(group, BlinkGroup) or not which(group):
                continue
            before = list(group.contacts)
            group.sortContacts()
            if outline is None:
                continue
            # the header's sort label follows what there is to sort by
            label = group.sortLabel() if len(group.availableSortModes()) > 1 else None
            if label != getattr(group, 'shown_sort_label', None):
                group.shown_sort_label = label
                outline.reloadItem_reloadChildren_(group, False)
            if before == group.contacts:
                continue
            outline.reloadItem_reloadChildren_(group, True)
            if selected is not None:
                row = outline.rowForItem_(selected)
                if row >= 0:
                    outline.selectRowIndexes_byExtendingSelection_(
                        NSIndexSet.indexSetWithIndex_(row), False)

    @objc.python_method
    def lastMessageTimeForRow(self, outline, item):
        """The time to show against a row, or None.

        The newest of the last call and the last message, the same in
        every group the contact appears in.
        """
        if not isinstance(item, BlinkContact):
            return None
        try:
            group = outline.parentForItem_(item)
            if not isinstance(group, BlinkGroup):
                return None
            if group.isAppOrderedGroup() or group.defaultSortMode() != GROUP_SORT_NAME:
                return group.recentTimeForContact(item)
            return None
        except Exception:
            return None

    @objc.python_method
    def lastMessagePreviewForRow(self, outline, item):
        """The typed text to quote on a row's second line, or None.

        In every group the contact appears in: the last thing said with them
        wins over the address or presence note the group would put there.
        """
        if not isinstance(item, BlinkContact):
            return None
        try:
            group = outline.parentForItem_(item)
            if isinstance(group, BlinkGroup):
                if group.isDeletedGroup():
                    return None     # a deleted contact shows its address
                return group.lastMessagePreviewForContact(item)
        except Exception:
            pass
        return None

    @objc.python_method
    @run_in_gui_thread
    def _NH_BlinkConversationPreviewChanged(self, notification):
        """Redraw the rows whose quoted message changed.

        keys None is a full load: every row of every group, still without
        reloadData, which would lose the scroll position.
        """
        keys = getattr(notification.data, 'keys', None)
        if keys is not None:
            for key in keys:
                self._reloadRowsForKey(key)
            return
        outline = getattr(self, 'contactOutline', None)
        if outline is None:
            return
        for group in self.allGroupsList:
            if isinstance(group, BlinkGroup):
                outline.reloadItem_reloadChildren_(group, True)

    @objc.python_method
    def _contactMatchesKey(self, contact, key):
        try:
            from SMSWindowManager import SMSWindowManager
            canonical = SMSWindowManager()._canonical_uri
            for uri in getattr(contact, 'uris', ()):
                if canonical(str(uri.uri)) == key:
                    return True
            identifier = getattr(contact, 'id', None)
            if identifier and canonical(str(identifier)) == key:
                return True
        except Exception:
            pass
        return False

    def outlineView_willDisplayCell_forTableColumn_item_(self, outline, cell, column, item):
        try:
            cell.setMessageIcon_(None)
            cell.setUnreadCount_(self.unreadCountForContact(item) if isinstance(item, BlinkContact) else 0)
            cell.setComposing_(self.composingForContact(item) if isinstance(item, BlinkContact) else False)
            cell.setSharingLocation_(self.sharingLocationForContact(item) if isinstance(item, BlinkContact) else False)
            # Only in the Messages group: elsewhere a row is a contact, not a
            # conversation, and stamping every one of them with a chat time
            # turns the address book into something it is not.
            cell.setLastMessageTime_(self.lastMessageTimeForRow(outline, item))
            cell.setLastMessagePreview_(self.lastMessagePreviewForRow(outline, item))

            if isinstance(item, BlinkContact):
                cell.setContact_(item)
            else:
                cell.setContact_(None)
                cell.setGroup_(item)
        except Exception:
            log_gui_exception('the contact list cell display (%s)' % type(item).__name__)

    def outlineView_toolTipForCell_rect_tableColumn_item_mouseLocation_(self, ov, cell, rect, tc, item, mouse):
        if isinstance(item, BlinkContact):
            from ContactMangler import mangled_text, mangled_uri
            # the whole presence note, which the row may have cut short, above the address
            note = ' '.join(str(getattr(item, 'presence_note', None) or '').split())
            if note:
                note = mangled_text(note, uri=getattr(item, 'uri', None), name=getattr(item, 'name', None))
                return ('%s\n%s' % (note, mangled_uri(item.uri)), rect)
            return (mangled_uri(item.uri), rect)
        else:
            return (None, rect)

    @objc.python_method
    def contactAddresses(self, item):
        """A contact's addresses, in the order it lists them."""
        uris = list(getattr(item, 'uris', ()) or ())
        if uris:
            return sorted(uris, key=lambda uri: uri.position
                          if uri.position is not None else sys.maxsize)
        return []

    @objc.python_method
    def addressSupportsMSRP(self, item, uri):
        """Whether a device at this address advertises MSRP file transfer.

        Presence, so it answers for who is online NOW -- which is what an
        MSRP session needs and what the address menu has always greyed
        items out on.
        """
        try:
            devices = list(item.presence_state['devices'].values())
        except Exception:
            return False
        return any(device for device in devices
                   if 'sip:%s' % uri in device['aor'] and 'file-transfer' in device['caps'])

    @objc.python_method
    def mergeBonjourContacts(self, sourceContact, targetContact):
        """Fold one Bonjour neighbour's conversation into another's.

        The same person on the same machine gets a new instance id when
        they reinstall, so their history splits in two: an old row nobody
        can reach any more and a live one with nothing in it. Dropping the
        dead one on the live one says they are the same, which is a thing
        only the user can know -- the two ids are genuinely different
        machines as far as anything here can tell.

        Everything moves: the messages, and the files stored under the old
        key, which are addressed by it and would otherwise be lost to the
        bubbles that reference them. The source row then has nothing left
        to exist for and goes.
        """
        if (sourceContact is targetContact or not sourceContact.id
                or not targetContact.id or sourceContact.id == targetContact.id):
            BlinkLogger().log_info('Not merging %r into %r: they are the same row'
                                   % (getattr(sourceContact, 'id', None),
                                      getattr(targetContact, 'id', None)))
            return False

        message = (NSLocalizedString("Move every message with %s into the conversation "
                                     "with %s?", "Label")
                   % (sourceContact.name, targetContact.name))
        message += "\n\n"
        message += (NSLocalizedString("They will be treated as the same neighbour from "
                                      "now on, and %s will no longer be listed "
                                      "separately.", "Label") % sourceContact.name)
        if not MergeContactController(message).runModal_(message):
            return False

        self._moveBonjourConversation(sourceContact, targetContact)
        return True

    @objc.python_method
    @run_in_green_thread
    def _moveBonjourConversation(self, sourceContact, targetContact):
        """The half that touches the history, off the GUI thread.

        ChatHistory answers through block_on, an eventlib primitive that
        only works from a green thread. Run from the drop -- which is
        AppKit, and so the main thread -- it raised "TwistedHub hub can
        only be instantiated once" AFTER queueing the update: the rows
        moved, and everything below the call did not happen. The row for
        the merged-away neighbour stayed in the list, its transfers stayed
        under the old key, and nothing was logged, which is exactly what
        this looked like from the outside.
        """
        from HistoryManager import ChatHistory, BONJOUR_LOCAL_URI
        from FileTransferCache import FileTransferCache
        moved = 0
        try:
            moved = ChatHistory().move_conversation(BONJOUR_LOCAL_URI,
                                                    sourceContact.id, targetContact.id)
            FileTransferCache().move_peer(BONJOUR_LOCAL_URI,
                                          sourceContact.id, targetContact.id)
        except Exception as e:
            BlinkLogger().log_error('Cannot merge %s into %s: %s'
                                    % (sourceContact.id, targetContact.id, e))
            return
        self._applyBonjourMerge(sourceContact, targetContact, moved)

    @objc.python_method
    @run_in_gui_thread
    def _applyBonjourMerge(self, sourceContact, targetContact, moved):
        """The half that touches the list and the open conversations."""
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
            manager.mergeConversations(sourceContact.id, targetContact.id)
            # The conversation under the old key has nothing left in it and
            # no row to be reached from, so an open viewer on it is looking
            # at a key nothing will mention again.
            manager.closeConversationForURI(sourceContact.id)
        except Exception as e:
            BlinkLogger().log_error('Cannot move the conversation state of %s: %s'
                                    % (sourceContact.id, e))

        group = self.bonjour_group
        group.conversation_keys.pop(sourceContact.id, None)
        group.note_conversation(targetContact.id, ISOTimestamp.now())
        # By identity OR by id: the group rebuilds its rows, so the object
        # the drop was started from is not necessarily the object in the
        # list by the time the history has answered.
        removed = 0
        for holder in (group.contacts, group.not_filtered_contacts):
            for existing in list(holder):
                if existing is sourceContact or getattr(existing, 'id', None) == sourceContact.id:
                    holder.remove(existing)
                    removed += 1
                    if existing is not sourceContact:
                        continue
        try:
            sourceContact.destroy()
        except Exception:
            pass
        group.sortContacts()
        BlinkLogger().log_info('Merged the Bonjour conversation %s into %s '
                               '(%d message(s), %d row(s) removed)'
                               % (sourceContact.id, targetContact.id, moved, removed))
        if not removed:
            BlinkLogger().log_error('The row for %s is still listed after the merge'
                                    % sourceContact.id)
        self.nc.post_notification("BlinkContactsHaveChanged", sender=group)

    def deliverDroppedFiles_(self, sender):
        """Send a drop that acceptDrop handed to the next run loop turn."""
        pending, self._pending_drop = self._pending_drop, None
        if pending is None:
            return
        table, account, item, filenames = pending
        try:
            self.sendDroppedFiles(table, account, item, filenames)
        except Exception as e:
            BlinkLogger().log_error('Cannot send the dropped files: %s' % e)

    @objc.python_method
    def previewDroppedFiles(self, table, item, filenames):
        """Show what is about to be sent. Returns what to send, or [] for no.

        The same window the composer's own attachments go through, so a
        file dropped on a row in the contact list is looked at -- and can
        be cropped, shrunk or thought better of -- exactly as one attached
        to a conversation is. A drop is one gesture that can miss by a row,
        which is the case this is here for.

        Folders go round it untouched: the preview shows files, and a
        dropped folder is not one until it has been zipped, which happens
        further down where both roads meet.
        """
        paths = [str(name) for name in (filenames or [])]
        files = [path for path in paths if os.path.isfile(path)]
        folders = [path for path in paths if path not in files]
        if not files:
            return paths
        try:
            from AttachmentPreview import confirm_attachments, prepare_attachments
        except Exception as e:
            # A preview that will not import must not cost the drop what it
            # was added to guard: the files go, as they did before there
            # was one.
            BlinkLogger().log_error('Cannot load the attachment preview: %s' % e)
            return paths

        try:
            window = table.window() if table is not None else None
        except Exception:
            window = None
        name = getattr(item, 'name', None) or str(getattr(item, 'uri', '') or '')
        title = (NSLocalizedString("Send to %s", "Label") % name) if name else None

        plan = confirm_attachments(files, window, title)
        if not plan:
            BlinkLogger().log_info('The files dropped on %s were not sent' % (name or 'a contact'))
            return []
        prepared = prepare_attachments(plan, window)
        if not prepared:
            BlinkLogger().log_info('The files dropped on %s were not sent: cancelled while '
                                   'they were being prepared' % (name or 'a contact'))
            return []
        return list(prepared) + folders

    @objc.python_method
    def accountForDroppedFiles(self, item):
        """Which account a drop on this contact should go out on.

        The one the conversation with them last used -- not whichever
        account the chooser happens to be pointing at. The two are not the
        same thing, and the difference had teeth: the chooser follows the
        conversation on screen, so dropping a file on a SIP contact while a
        Bonjour neighbour was selected sent it out on bonjour@local. That
        account has no upload service, which took the drop down the "no web
        target" road without a word, offered the file over MSRP, and filed
        the transfer under bonjour@local -- in a conversation with an
        address that had seventy-odd messages sitting on another account.

        Bonjour is never the answer for a contact with an address, whatever
        the default is: it cannot upload, it does not register, and it has
        nothing to do with reaching them.
        """
        addresses = [str(uri.uri) for uri in self.contactAddresses(item)] \
            or [str(getattr(item, 'uri', '') or '')]
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
        except Exception as e:
            BlinkLogger().log_debug('Cannot ask which account this conversation uses: %s' % e)
            manager = None
        if manager is not None:
            for address in addresses:
                if not address:
                    continue
                try:
                    known = manager.accountForRemoteURI(address)
                except Exception as e:
                    BlinkLogger().log_debug('Cannot read the account of the conversation '
                                            'with %s: %s' % (address, e))
                    continue
                if known is not None and known is not BonjourAccount():
                    return known

        account = AccountManager().default_account
        if account is not None and account is not BonjourAccount():
            return account
        # No conversation to learn from and the default cannot reach a SIP
        # address. Any enabled account is a better answer than one that
        # would turn the drop into an MSRP transfer filed under bonjour.
        fallback = next((candidate for candidate in AccountManager().get_accounts()
                         if candidate is not BonjourAccount() and candidate.enabled), None)
        if fallback is None:
            # Nothing else registered. Bonjour reaches a SIP address badly
            # -- no proxy, no upload -- but it does reach it, and refusing
            # the drop outright would be a worse answer than the one that
            # has been working.
            return account
        if account is not None:
            BlinkLogger().log_info('The default account is %s, which cannot reach a SIP '
                                   'contact; the drop goes out on %s'
                                   % (account.id, fallback.id))
        return fallback

    @objc.python_method
    def sendDroppedFiles(self, table, account, item, filenames):
        """Route files dropped on a contact, asking first when it is a choice.

        MSRP is the floor, not one of two candidates: a drop is never
        refused for want of a road, and anything an upload cannot carry
        goes out as a file transfer. Only the upload has to earn its turn.

        Three outcomes, in the order they are decided:

          * An upload is possible and the Messages pane is already open --
            upload, without asking. The drop lands in a conversation on
            screen, so there is nothing to explain.
          * No upload possible -- MSRP, keeping the address menu a contact
            with several addresses has always had.
          * An upload is possible but the pane is closed -- ask. An upload
            waits on the server for whenever they next open the app; MSRP
            needs them online now. That is a real difference and only the
            user knows which one they meant.
        """
        manager = self.sessionControllersManager

        # Before the road is chosen, not after: what is being sent is the
        # same question whichever way it travels, and asking it once here
        # keeps the menu below carrying the files the user actually
        # approved rather than the ones they dropped.
        filenames = self.previewDroppedFiles(table, item, filenames)
        if not filenames:
            return False

        if isinstance(item, BonjourBlinkContact):
            # Through the conversation, like an upload, not straight to an
            # MSRP session. The conversation is what builds the file
            # transfer envelope, keeps its own copy, draws the bubble and
            # writes the history row -- a drop that went round it left
            # nothing behind but a transfer in a window somewhere else.
            #
            # It is also what holds the file when the neighbour is not on
            # the network, instead of the drop failing outright.
            #
            # A Bonjour neighbour is addressed by instance id: there is no
            # upload target to weigh against, so none of the choosing below
            # applies to them.
            BlinkLogger().log_info('Files dropped on the Bonjour neighbour %s: '
                                   'file transfer, the only road bonjour@local has'
                                   % (item.name or item.id))
            if manager.send_files_to_conversation(account, str(item.uri), filenames,
                                                  instance_id=item.id):
                return True
            BlinkLogger().log_error('Cannot hand the dropped files to the conversation '
                                    'with %s; offering them over MSRP instead' % item.id)
            return self._sendDroppedFilesTo(manager, account, str(item.uri),
                                            filenames, route='msrp')

        addresses = self.contactAddresses(item)
        strings = [str(uri.uri) for uri in addresses] or [str(item.uri)]

        # Which address an upload would go to, decided rather than asked:
        # the one this contact last exchanged messages with. See
        # upload_address. None means no address has history, so there is
        # nothing to suggest an upload would arrive -- and then the answer
        # is MSRP, whatever the file transfer media type is set to.
        # send_files_to_contact has its own say about that; refusing the
        # drop here would only mean deciding it twice, once silently.
        web_target = manager.upload_address(account, strings)
        pane_open = self.messagesPaneIsOpen()

        # Said out loud, because until it was, a drop that went out over
        # MSRP looked identical whether the account had no upload service,
        # the address had never been messaged, or the user had picked File
        # Transfer from the menu -- and the difference is the whole
        # question when a file leaves by the road nobody expected.
        # upload_address folds the first two into one None, so the reason
        # is worked out here rather than read off it.
        if web_target:
            reason = 'uploading to %s' % web_target
        elif not manager.account_can_upload(account):
            reason = '%s has no upload service' % account.id
        else:
            reason = 'no messages on record with %s' % ', '.join(strings)
        BlinkLogger().log_info(
            'Files dropped on %s: account %s, %s, messages pane %s -> %s'
            % (getattr(item, 'name', None) or strings[0], account.id, reason,
               'open' if pane_open else 'closed',
               'web upload' if (web_target and pane_open)
               else ('file transfer' if not web_target and len(strings) == 1
                     else 'the menu')))

        if web_target and pane_open:
            return self._sendDroppedFilesTo(manager, account, web_target,
                                            filenames, route='web')

        # MSRP alone. Its address menu stays: an MSRP session goes to a
        # DEVICE, and which of a contact's addresses has one online right
        # now is a real question with a visible answer in the menu.
        if not web_target and len(strings) == 1:
            return self._sendDroppedFilesTo(manager, account, strings[0],
                                            filenames, route='msrp')

        return self._showFileDropMenu(table, account, item, filenames,
                                      addresses or None, web_target)

    @objc.python_method
    def messagesPaneIsOpen(self):
        try:
            return bool(NSApp.delegate().contactsWindowController.isMessagesPaneVisible())
        except Exception:
            return False

    @objc.python_method
    def _sendDroppedFilesTo(self, manager, account, uri, filenames, route):
        try:
            manager.send_files_to_contact(account, uri, filenames, route=route)
        except Exception as e:
            BlinkLogger().log_error('Cannot send the dropped files to %s: %s' % (uri, e))
            return False
        return True

    ROUTE_TITLES = {
        'web': NSLocalizedString("Web Upload", "Menu item"),
        'msrp': NSLocalizedString("File Transfer", "Menu item"),
    }

    @objc.python_method
    def _showFileDropMenu(self, table, account, item, filenames, addresses,
                          web_target):
        """Put the remaining choice in a menu.

        Only two shapes are left, because the upload never asks which
        address:

          * No upload possible, several addresses -- the address menu this
            drop has always shown.
          * Upload possible, pane closed -- Web Upload as one item, and
            File Transfer either as one item or as a submenu of addresses.
            An upload waits on the server for whenever they next open the
            app; MSRP needs a device online now. Only the user knows which
            they meant.
        """
        try:
            point = table.window().convertScreenToBase_(NSEvent.mouseLocation())
            event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                NSLeftMouseUp, point, 0, NSDate.timeIntervalSinceReferenceDate(),
                table.window().windowNumber(), table.window().graphicsContext(), 0, 1, 0)
        except Exception as e:
            BlinkLogger().log_error('Cannot place the file drop menu: %s' % e)
            return False

        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        def address_item(into, uri, route, indent):
            """One address, on the MSRP road -- the only one that asks."""
            from ContactMangler import mangled_uri
            entry = into.addItemWithTitle_action_keyEquivalent_(
                '%s (%s)' % (mangled_uri(uri.uri), format_uri_type(uri.type)), "userDropedFileOnContact:", "")
            entry.setIndentationLevel_(indent)
            entry.setTarget_(self)
            entry.setRepresentedObject_({'account': account, 'uri': str(uri.uri),
                                         'filenames': filenames, 'route': route})
            # Greyed unless a device at that address is online and says it
            # does file transfer: an MSRP session has to reach a device.
            entry.setEnabled_(self.addressSupportsMSRP(item, uri.uri))
            return entry

        def plain_item(into, title, uri, route, enabled):
            entry = into.addItemWithTitle_action_keyEquivalent_(
                title, "userDropedFileOnContact:", "")
            entry.setIndentationLevel_(1)
            entry.setTarget_(self)
            entry.setRepresentedObject_({'account': account, 'uri': str(uri),
                                         'filenames': filenames, 'route': route})
            entry.setEnabled_(enabled)
            return entry

        if web_target is None:
            heading = menu.addItemWithTitle_action_keyEquivalent_(
                NSLocalizedString("Send File To Address", "Menu item"), "", "")
            heading.setEnabled_(False)
            for uri in addresses or ():
                address_item(menu, uri, 'msrp', 1)
        else:
            heading = menu.addItemWithTitle_action_keyEquivalent_(
                NSLocalizedString("Send File Using", "Menu item"), "", "")
            heading.setEnabled_(False)

            plain_item(menu, self.ROUTE_TITLES['web'], web_target, 'web', True)

            # File Transfer is always offered. It is the road that is
            # always there, and greying it out on this menu would leave a
            # drop with one option and a dead entry beside it.
            title = self.ROUTE_TITLES['msrp']
            if addresses and len(addresses) > 1:
                # The address question survives only on this road, so only
                # this road gets a submenu.
                entry = menu.addItemWithTitle_action_keyEquivalent_(title, "", "")
                entry.setIndentationLevel_(1)
                entry.setEnabled_(True)
                submenu = NSMenu.alloc().init()
                submenu.setAutoenablesItems_(False)
                for uri in addresses:
                    address_item(submenu, uri, 'msrp', 0)
                menu.setSubmenu_forItem_(submenu, entry)
            else:
                only = addresses[0].uri if addresses else web_target
                plain_item(menu, title, only, 'msrp',
                           self.addressSupportsMSRP(item, only))

        NSMenu.popUpContextMenu_withEvent_forView_(menu, event, table)
        return True

    @objc.python_method
    def dragCameFromContact(self, source, item):
        """Whether a drag started in this contact's own conversation.

        Answers the round trip: a file dragged out of a message bubble and
        dropped back on the contact who sent it. Compared by address
        rather than by object, since the conversation is keyed by URI and
        a contact can hold several.

        Any other destination is left alone -- dragging a file from one
        conversation onto a different contact is forwarding, which is a
        real thing to want.
        """
        if source is None or item is None:
            return False
        try:
            pane = NSApp.delegate().contactsWindowController.messagePaneController
            if pane is None:
                return False
            origin = pane.dragOriginURI(source)
        except Exception:
            return False
        if not origin:
            return False

        def bare(uri):
            return sip_prefix_pattern.sub('', str(uri or '')).split(';')[0].strip().lower()

        origin = bare(origin)
        if not origin:
            return False
        addresses = [item.uri] + [uri.uri for uri in getattr(item, 'uris', ())]
        return any(bare(address) == origin for address in addresses)

    @objc.python_method
    def logFileDragHighlight(self, info, item, highlighted, reason=None):
        """Log the blue highlight a file drag draws on a contact row.

        AppKit asks validateDrop again for every few points the pointer
        moves, and the answer is what paints the row: one hover across the
        list would otherwise write a hundred identical lines. So only the
        changes are logged -- the row the highlight lands on, the row it
        leaves, and a row that stays under the pointer but turns from a
        drop target into a refusal.

        Keyed on the drag's sequence number as well as the row, so the
        next drag over the same contact is a new line rather than a
        repeat swallowed by the one before it.
        """
        try:
            sequence = info.draggingSequenceNumber()
        except Exception:
            sequence = None
        key = (sequence, id(item) if item is not None else None,
               bool(highlighted), reason)
        if key == self._drag_highlight:
            return
        self._drag_highlight = key

        name = None
        if item is not None:
            name = getattr(item, 'name', None) or str(getattr(item, 'uri', '') or '')
        if highlighted:
            BlinkLogger().log_info('Drag: %s is highlighted, the files would be '
                                   'sent there' % (name or 'a contact'))
        elif name:
            BlinkLogger().log_info('Drag: %s is not highlighted: %s'
                                   % (name, reason or 'it cannot take the files'))
        else:
            BlinkLogger().log_debug('Drag: nothing is highlighted: %s'
                                    % (reason or 'not over a contact'))

    # drag and drop
    def outlineView_validateDrop_proposedItem_proposedChildIndex_(self, table, info, proposed_item, index):
        self.drop_on_contact_index = None
        if info.draggingPasteboard().availableTypeFromArray_([NSFilenamesPboardType]):
            if index != NSOutlineViewDropOnItemIndex or not isinstance(proposed_item, (BlinkPresenceContact, BonjourBlinkContact, SearchResultContact)):
                self.logFileDragHighlight(info, None, False,
                                          'not over a contact that can be sent files')
                return NSDragOperationNone
            fnames = info.draggingPasteboard().propertyListForType_(NSFilenamesPboardType)
            if not all(os.path.isfile(f) or os.path.isdir(f) for f in fnames):
                self.logFileDragHighlight(info, proposed_item, False,
                                          'what is being dragged is not a file on disc')
                return NSDragOperationNone
            if self.dragCameFromContact(info.draggingSource(), proposed_item):
                # Dragged out of this contact's own conversation and let go
                # on the contact again. Sending someone back the file they
                # just sent you is never what a hand slipping means, and
                # without this it goes out as a second transfer.
                self.logFileDragHighlight(info, proposed_item, False,
                                          'the file was dragged out of this '
                                          'contact\'s own conversation')
                return NSDragOperationNone
            self.logFileDragHighlight(info, proposed_item, True)
            return NSDragOperationCopy
        elif info.draggingPasteboard().availableTypeFromArray_(["x-blink-audio-session"]):
            source = info.draggingSource()
            if source.delegate is None or not source.delegate.canTransfer or not source.delegate.transferEnabled:
                return NSDragOperationNone

            if source.delegate.sessionController.account is not BonjourAccount() and isinstance(proposed_item, BonjourBlinkContact):
                return NSDragOperationNone

            if index != NSOutlineViewDropOnItemIndex or not isinstance(proposed_item, BlinkContact):
                return NSDragOperationNone

            return NSDragOperationGeneric
        else:
            if info.draggingSource() != table:
                return NSDragOperationNone

            group, blink_contact = eval(info.draggingPasteboard().stringForType_("dragged-contact"))
            if blink_contact is None:
                # Dragging a group
                if isinstance(proposed_item, BlinkContact):
                    proposed_item = table.parentForItem_(proposed_item)

                if proposed_item == self.groupsList[group]:
                    return NSDragOperationNone

                if proposed_item is not None and proposed_item is self.unread_group:
                    i = 0       # nothing goes above the Unread group
                else:
                    try:
                        i = self.groupsList.index(proposed_item)
                    except ValueError:
                        i = len(self.groupsList)
                        if group == i-1:
                            return NSDragOperationNone

                table.setDropItem_dropChildIndex_(None, i + self.groupsListOffset)
                return NSDragOperationMove
            else:
                # Dragging a contact
                sourceGroup = self.groupsList[group]

                if isinstance(sourceGroup, LdapSearchResultContact):
                    return NSDragOperationNone

                if isinstance(sourceGroup, BlinkGroup):
                    sourceContact = sourceGroup.contacts[blink_contact]
                else:
                    sourceContact = None

                #if isinstance(sourceGroup, BonjourBlinkGroup):
                #    return NSDragOperationNone

                if isinstance(sourceContact, BlinkBlockedPresenceContact):
                    return NSDragOperationNone

                if isinstance(proposed_item, BlockedGroup):
                    return NSDragOperationNone

                if isinstance(proposed_item, OnlineGroup):
                    return NSDragOperationNone

                if isinstance(proposed_item, BlinkBlockedPresenceContact):
                    return NSDragOperationNone

                if isinstance(proposed_item, BlinkGroup):
                    # Dragged a contact to a group
                    targetGroup = proposed_item

                    if not targetGroup or not targetGroup.add_contact_allowed:
                        return NSDragOperationNone

                    if sourceGroup == targetGroup:
                        return NSDragOperationNone

                    if not targetGroup.add_contact_allowed:
                        return NSDragOperationNone

                    if isinstance(sourceContact, BlinkPresenceContact) and sourceContact in targetGroup.contacts:
                        return NSDragOperationNone

                    position = len(proposed_item.contacts) if index == NSOutlineViewDropOnItemIndex else index
                    table.setDropItem_dropChildIndex_(proposed_item, position)

                    if isinstance(sourceContact, SystemAddressBookBlinkContact):
                        # Contacts coming from the system AddressBook are copied
                        return NSDragOperationCopy

                    if is_favorites_group(targetGroup.group):
                        return NSDragOperationCopy
                    return NSDragOperationMove
                else:
                    # Dragged a contact on another contact
                    if type(sourceContact) is BonjourBlinkContact:
                        # Two neighbours: not an address book merge -- there
                        # is no address book entry behind either -- but the
                        # merge of their two conversations, which is what
                        # acceptDrop does with this pair. Only onto another
                        # neighbour, and never onto itself.
                        if type(proposed_item) is not BonjourBlinkContact:
                            BlinkLogger().log_debug(
                                'Not dropping the neighbour %s on %r: only another '
                                'neighbour can take their conversation'
                                % (sourceContact.id, proposed_item))
                            return NSDragOperationNone
                        if proposed_item is sourceContact or proposed_item.id == sourceContact.id:
                            return NSDragOperationNone
                    elif not isinstance(proposed_item, BlinkPresenceContact):
                        return NSDragOperationNone

                    targetGroup = table.parentForItem_(proposed_item)

                    if targetGroup is None:
                        return NSDragOperationNone

                    try:
                        self.drop_on_contact_index = targetGroup.contacts.index(proposed_item)
                    except ValueError:
                        return NSDragOperationNone
                    return NSDragOperationCopy

    def outlineView_acceptDrop_item_childIndex_(self, table, info, item, index):
        if info.draggingPasteboard().availableTypeFromArray_([NSFilenamesPboardType]):
            if index != NSOutlineViewDropOnItemIndex or not isinstance(item, (BlinkPresenceContact, BonjourBlinkContact)):
                return False
            if self.dragCameFromContact(info.draggingSource(), item):
                return False
            filenames =[unicodedata.normalize('NFC', file) for file in info.draggingPasteboard().propertyListForType_(NSFilenamesPboardType)]
            account = BonjourAccount() if isinstance(item, BonjourBlinkContact) \
                else self.accountForDroppedFiles(item)
            # MSRP file transfer being switched off is no longer the end of
            # it: an upload through SylkServer is a different road to the
            # same place and does not need the MSRP media type at all. Only
            # refuse when NEITHER route is open.
            if not filenames or not account:
                return False
            # Handed to the next turn of the run loop rather than done
            # here. The preview is a modal window, and opening one while
            # AppKit still believes a drag is in progress leaves the drag
            # image on screen and the pointer in a state nobody asked for.
            # The drop is accepted either way; what follows is the send.
            self._pending_drop = (table, account, item, filenames)
            self.performSelector_withObject_afterDelay_('deliverDroppedFiles:', None, 0.0)
            return True
        elif info.draggingPasteboard().availableTypeFromArray_(["x-blink-audio-session"]):
            source = info.draggingSource()
            if index != NSOutlineViewDropOnItemIndex or not isinstance(item, BlinkContact) or not isinstance(source, AudioSession):
                return False
            if source.delegate is None:
                return False
            if not source.delegate.canTransfer or not source.delegate.transferEnabled:
                return False
            if len(item.uris) == 1:
                source.delegate.transferSession(item.uri)
            else:
                row = table.rowForItem_(item)
                point = table.window().convertScreenToBase_(NSEvent.mouseLocation())
                event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                                                                                NSLeftMouseUp, point, 0, NSDate.timeIntervalSinceReferenceDate(), table.window().windowNumber(),
                                                                                table.window().graphicsContext(), 0, 1, 0)
                transfer_menu = NSMenu.alloc().init()
                titem = transfer_menu.addItemWithTitle_action_keyEquivalent_(NSLocalizedString("Transfer Call To", "Menu item"), "", "")
                titem.setEnabled_(False)
                from ContactMangler import mangled_uri
                for uri in item.uris:
                    titem = transfer_menu.addItemWithTitle_action_keyEquivalent_('%s (%s)' % (mangled_uri(uri.uri), format_uri_type(uri.type)), "userClickedBlindTransferMenuItem:", "")
                    titem.setIndentationLevel_(1)
                    titem.setTarget_(self)
                    titem.setRepresentedObject_({'source': source, 'destination': uri.uri})

                NSMenu.popUpContextMenu_withEvent_forView_(transfer_menu, event, table)

            return True
        else:
            if info.draggingSource() != table:
                return False
            group, blink_contact = eval(info.draggingPasteboard().stringForType_("dragged-contact"))
            if blink_contact is None:
                # Dragging a group
                index = max(index - self.groupsListOffset, 0)
                g = self.groupsList[group]
                del self.groupsList[group]
                if group > index:
                    self.groupsList.insert(index, g)
                else:
                    self.groupsList.insert(index-1, g)
                table.reloadData()
                if table.selectedRow() >= 0:
                    table.selectRowIndexes_byExtendingSelection_(NSIndexSet.indexSetWithIndex_(table.rowForItem_(g)), False)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
                return True
            else:
                # Dragging a contact
                sourceGroup = self.groupsList[group]
                sourceContact = sourceGroup.contacts[blink_contact]
                addressbook_manager = AddressbookManager()
                if isinstance(item, BlinkGroup):
                    targetGroup = item

                    if isinstance(sourceContact, SystemAddressBookBlinkContact) or isinstance(sourceGroup, HistoryBlinkGroup):
                        # TODO: Migrate all URIs for system addressbook contacts
                        try:
                            uri_type = next((uri.type for uri in sourceContact.uris if uri.uri == sourceContact.uri))
                        except StopIteration:
                            uri_type = None
                        self.addContact(uris=[(sourceContact.uri, uri_type)], name=sourceContact.name, group=targetGroup)
                        return False

                    unblocking = (not is_favorites_group(targetGroup.group) and sourceGroup.remove_contact_allowed
                                  and self.isBlockedBlinkGroup(sourceGroup) and not self.isBlockedBlinkGroup(targetGroup))
                    if unblocking and not self.confirmUnblock([sourceContact]):
                        return False

                    if (self.isBlockedBlinkGroup(targetGroup) and not self.isBlockedBlinkGroup(sourceGroup)
                            and not isinstance(sourceContact, BlinkPendingWatcher) and getattr(sourceContact, 'contact', None) is not None):
                        # dropped on Blocked: blocked, as the menu's Block does
                        block_contacts([sourceContact.contact])
                        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
                        return True

                    if unblocking and getattr(sourceContact, 'contact', None) is not None:
                        with addressbook_manager.transaction():
                            targetGroup.group.contacts.add(sourceContact.contact)
                            targetGroup.group.save()
                        unblock_contacts([sourceContact.contact])
                        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
                        return True

                    with addressbook_manager.transaction():
                        if isinstance(sourceContact, BlinkPendingWatcher):
                            contact = Contact()
                            contact.uris = sourceContact.uris
                            contact.name = sourceContact.name
                            contact.presence.policy = 'allow'
                            contact.presence.subscribe = True
                            contact.save()
                            targetGroup.group.contacts.add(contact)
                        else:
                            targetGroup.group.contacts.add(sourceContact.contact)
                        targetGroup.group.save()
                        self.nc.post_notification("BlinkContactsHaveChanged", sender=targetGroup)

                        if not is_favorites_group(targetGroup.group) and sourceGroup.remove_contact_allowed:
                            sourceGroup.group.contacts.remove(sourceContact.contact)
                            sourceContact.contact.destroy()
                            sourceGroup.group.save()
                            self.nc.post_notification("BlinkContactsHaveChanged", sender=sourceGroup)

                    row = table.rowForItem_(sourceContact)
                    if row>=0:
                        table.scrollRowToVisible_(row)
                    if table.selectedRow() >= 0:
                        table.selectRowIndexes_byExtendingSelection_(NSIndexSet.indexSetWithIndex_(row if row>=0 else 0), False)
                    return True
                else:


                    targetGroup = table.parentForItem_(item)
                    targetContact = self.listedRow(targetGroup.contacts[self.drop_on_contact_index])

                    # Two Bonjour rows are two MACHINES, not two address book
                    # entries, and there is no address book entry behind
                    # either to merge. What they do have is a conversation
                    # each, and the reason to drop one on the other is that
                    # they turn out to be the same person -- a neighbour who
                    # reinstalled and came back under a new instance id.
                    if (type(sourceContact) is BonjourBlinkContact
                            and type(targetContact) is BonjourBlinkContact):
                        BlinkLogger().log_info('Dropped the Bonjour neighbour %s (%s) on '
                                               '%s (%s)'
                                               % (sourceContact.name, sourceContact.id,
                                                  targetContact.name, targetContact.id))
                        return self.mergeBonjourContacts(sourceContact, targetContact)

                    if targetContact.contact is None:
                        # Nothing to merge into: a row with no address book
                        # entry behind it. Everything below writes to
                        # targetContact.contact.uris, which is None here.
                        return False

                    target_uris = {uri.uri for uri in targetContact.contact.uris}
                    if isinstance(sourceContact, BonjourBlinkContact) and  sourceContact.id in target_uris:
                        return False

                    if (sourceContact.name == targetContact.name):
                        message = NSLocalizedString("Would you like to consolidate the two contacts into %s", "Label") % targetContact.name + ' (%s)?' % targetContact.uri
                    else:
                        message = NSLocalizedString("Would you like to merge %s ", "Label") % sourceContact.name + " " + NSLocalizedString("and", "Label") + " " + targetContact.name + NSLocalizedString(" contacts into %s", "Label") % targetContact.name + " (%s)?" % targetContact.uri

                    merge_controller = MergeContactController(message)
                    ret = merge_controller.runModal_(message)
                    if ret == False:
                        return False

                    target_changed = False

                    if isinstance(sourceContact, BlinkPendingWatcher):
                        if sourceContact.uri not in target_uris:
                            uri = sourceContact.uris[0]
                            targetContact.contact.uris.add(ContactURI(uri=uri.uri, type=(uri.type or '').lower() or None))
                            targetContact.contact.presence.policy = 'allow'
                            targetContact.contact.presence.subscribe = True
                            target_changed = True
                    else:
                        if sourceContact.contact is not None:
                            for uri in (uri for uri in sourceContact.contact.uris if uri.uri not in target_uris):
                                targetContact.contact.uris.add(ContactURI(uri=uri.uri, type=(uri.type or '').lower() or None))
                                target_changed = True
                        elif isinstance(sourceContact, BonjourBlinkContact):
                            targetContact.contact.uris.add(ContactURI(uri=sourceContact.id, type='Bonjour'))
                            target_changed = True

                        if targetContact.avatar is DefaultUserAvatar() and sourceContact.avatar is not DefaultUserAvatar():
                            avatar = PresenceContactAvatar(sourceContact.avatar.icon)
                            avatar.path = avatar.path_for_contact(targetContact.contact)
                            avatar.save()
                            targetContact.avatar = avatar

                    with addressbook_manager.transaction():
                        if target_changed:
                            targetContact.contact.save()
                        if isinstance(sourceContact, BlinkPresenceContact):
                            sourceContact.contact.delete()

                    self.nc.post_notification("BlinkContactsHaveChanged", sender=targetGroup)

                    return True

    def outlineView_writeItems_toPasteboard_(self, table, items, pboard):
        if isinstance(items[0], BlinkGroup):
            try:
                group = self.groupsList.index(items[0])
            except ValueError:
                return False
            else:
                pboard.declareTypes_owner_(NSArray.arrayWithObject_("dragged-contact"), self)
                pboard.setString_forType_(str((group, None)), "dragged-contact")
                return True
        else:
            sourceGroup = table.parentForItem_(items[0])
            if sourceGroup is not None and sourceGroup is self.unread_group:
                # dragged as the row the same contact has in the other groups
                row = self.listedRow(items[0])
                if row is items[0]:
                    return False        # a conversation no contact has
                items = [row]
                sourceGroup = next(group for group in self.groupsList if any(contact is row for contact in group.contacts))
            if isinstance(sourceGroup, BlinkGroup):
                contact_index = sourceGroup.contacts.index(items[0])
                group_index = self.groupsList.index(sourceGroup)
                pboard.declareTypes_owner_(["dragged-contact", "x-blink-sip-uri"], self)
                pboard.setString_forType_(str((group_index, contact_index)), "dragged-contact")
                pboard.setString_forType_(items[0].uri, "x-blink-sip-uri")
                return True
            else:
                # dragging results from search
                if isinstance(items[0], BlinkPresenceContact):
                    model = NSApp.delegate().contactsWindowController.model
                    group_index = model.groupsList.index(model.all_contacts_group)
                    contact_index = model.all_contacts_group.contacts.index(items[0])
                    pboard.declareTypes_owner_(["dragged-contact", "x-blink-sip-uri"], self)
                    pboard.setString_forType_(str((group_index, contact_index)), "dragged-contact")
                    pboard.setString_forType_(items[0].uri, "x-blink-sip-uri")
                elif isinstance(items[0], SystemAddressBookBlinkContact):
                    model = NSApp.delegate().contactsWindowController.model
                    group_index = model.groupsList.index(model.addressbook_group)
                    contact_index = model.addressbook_group.contacts.index(items[0])
                    pboard.declareTypes_owner_(["dragged-contact", "x-blink-sip-uri"], self)
                    pboard.setString_forType_(str((group_index, contact_index)), "dragged-contact")
                    pboard.setString_forType_(items[0].uri, "x-blink-sip-uri")
                else:
                    pboard.declareTypes_owner_(["x-blink-sip-uri"], self)
                    pboard.setString_forType_(items[0].uri, "x-blink-sip-uri")
                return True

    @objc.IBAction
    def userDropedFileOnContact_(self, sender):
        object = sender.representedObject()
        self.sessionControllersManager.send_files_to_contact(
            object['account'], object['uri'], object['filenames'],
            route=object.get('route'))

    def userClickedBlindTransferMenuItem_(self, sender):
        source = sender.representedObject()['source']
        destination = sender.representedObject()['destination']
        source.delegate.transferSession(destination)


class SearchContactListModel(CustomListModel):
    def init(self):
        return self


@implementer(IObserver)
class ContactListModel(CustomListModel):
    """Blink Contacts List Model main implementation"""
    contactOutline = objc.IBOutlet()
    nc = NotificationCenter()
    pending_watchers_map = {}
    active_watchers_map = {}
    # Show the "New Contact Request" system notification only once per
    # application launch, no matter how many winfo updates arrive.
    pending_watcher_notification_shown = False
    # Group ids to place at the top the next time they are activated, asked
    # for by whoever creates them. Consumed on use.
    groups_to_promote = set()

    def init(self):
        self.all_contacts_group = AllContactsBlinkGroup()
        self.pending_watchers_group = PendingWatchersGroup()
        self.blocked_contacts_group = BlockedGroup()
        self.online_contacts_group = OnlineGroup()
        self.unread_group = UnreadBlinkGroup()
        self.no_group = NoBlinkGroup()
        self.bonjour_group = BonjourBlinkGroup()
        self.addressbook_group = AddressBookBlinkGroup()
        self.missed_calls_group = MissedCallsBlinkGroup()
        self.outgoing_calls_group = OutgoingCallsBlinkGroup()
        self.incoming_calls_group = IncomingCallsBlinkGroup()
        self.voicemail_group = VoicemailBlinkGroup()
        self.contact_backup_timer = None

        return self

    def awakeFromNib(self):
        self.nc.add_observer(self, name="BlinkUnreadMessageCountChanged")
        self.nc.add_observer(self, name="BlinkComposingStateChanged")
        self.nc.add_observer(self, name="BlinkLocationSharingStateChanged")
        self.nc.add_observer(self, name="BlinkConversationOrderChanged")
        self.nc.add_observer(self, name="BlinkConversationPreviewChanged")
        self.nc.add_observer(self, name="BlinkOnlineContactMustBeRemoved")
        self.nc.add_observer(self, name="BonjourAccountDidAddNeighbour")
        self.nc.add_observer(self, name="BonjourAccountDidUpdateNeighbour")
        self.nc.add_observer(self, name="BonjourAccountDidRemoveNeighbour")
        self.nc.add_observer(self, name="CFGSettingsObjectDidChange")
        self.nc.add_observer(self, name="AddressbookContactWasActivated")
        self.nc.add_observer(self, name="AddressbookContactWasDeleted")
        self.nc.add_observer(self, name="AddressbookContactDidChange")
        # A stored avatar arrived, was replaced or went away (AccountStorage).
        self.nc.add_observer(self, name="BlinkContactAvatarDidChange")
        self.nc.add_observer(self, name="AddressbookGroupWasCreated")
        # The moment the addressbook can be trusted to reflect the server,
        # and so the only moment at which "there is no Calls group" is a
        # fact rather than a race. See calls_group_startup_check.
        self.nc.add_observer(self, name="XCAPManagerDidReloadData")
        self.nc.add_observer(self, name="SylkServerConfigurationDidChange")
        self.nc.add_observer(self, name="AddressbookGroupWasActivated")
        self.nc.add_observer(self, name="AddressbookGroupWasDeleted")
        self.nc.add_observer(self, name="AddressbookGroupDidChange")
        self.nc.add_observer(self, name="AddressbookPolicyWasActivated")
        self.nc.add_observer(self, name="AddressbookPolicyWasDeleted")
        self.nc.add_observer(self, name="VirtualGroupWasActivated")
        self.nc.add_observer(self, name="VirtualGroupWasDeleted")
        self.nc.add_observer(self, name="VirtualGroupDidChange")
        self.nc.add_observer(self, name="SIPAccountDidActivate")
        self.nc.add_observer(self, name="SIPAccountDidDeactivate")
        self.nc.add_observer(self, name="SIPApplicationDidStart")
        self.nc.add_observer(self, name="SIPApplicationWillStart")
        self.nc.add_observer(self, name="SIPApplicationWillEnd")
        self.nc.add_observer(self, name="AudioCallLoggedToHistory")
        self.nc.add_observer(self, name="SIPAccountGotPresenceWinfo")
        self.nc.add_observer(self, name="BlinkAccountGotMessageSummary")

        # Stored contact avatars: startup diff on BlinkAddressbookDidSettle,
        # pending uploads when a token arrives. docs/CONTACT-AVATARS.md
        from AccountStorage import AccountStorage
        AccountStorage().start()
        # The PGP key escrow in the account storage (SylkServer docs/PRIVATE-KEY-STORAGE.md)
        from KeyStorage import KeyStorage
        KeyStorage().start()

        ns_nc = NSNotificationCenter.defaultCenter()
        ns_nc.addObserver_selector_name_object_(self, "groupExpanded:", NSOutlineViewItemDidExpandNotification, self.contactOutline)
        ns_nc.addObserver_selector_name_object_(self, "groupCollapsed:", NSOutlineViewItemDidCollapseNotification, self.contactOutline)
        #ns_nc.addObserver_selector_name_object_(self, "reloadAddressbook:", AddressBook.kABDatabaseChangedNotification, None)
        ns_nc.addObserver_selector_name_object_(self, "reloadAddressbook:", AddressBook.kABDatabaseChangedExternallyNotification, None)

    def groupCollapsed_(self, notification):
        group = notification.userInfo()["NSObject"]
        if group.group:
            group.group.expanded = False
            group.group.save()

    def groupExpanded_(self, notification):
        group = notification.userInfo()["NSObject"]
        if group.group:
            group.group.expanded = True
            group.group.save()

    def reloadAddressbook_(self, notification):
        settings = SIPSimpleSettings()
        if settings.contacts.enable_address_book:
            self.addressbook_group.loadAddressBook(notification.userInfo())

    @objc.python_method
    def hasContactMatchingURI(self, uri, exact_match=False, skip_system_address_book=False):
        # add System AB group at the end so that we find contacts there as a last resort
        groupsList = self.groupsList[:]
        try:
            groupsList.remove(self.addressbook_group)
        except ValueError:
            pass
        else:
            if not skip_system_address_book:
                groupsList.append(self.addressbook_group)

        return any(blink_contact.matchesURI(uri, exact_match) for group in groupsList if not group.ignore_search for blink_contact in group.contacts)

    @objc.python_method
    def getFirstContactMatchingURI(self, uri, exact_match=False):
        # add System AB group at the end so that we find contacts there as a last resort
        groupsList = self.groupsList[:]
        try:
            groupsList.remove(self.addressbook_group)
        except ValueError:
            pass
        else:
            groupsList.append(self.addressbook_group)
            
        if uri is None:
            return None

        try:
            return next(blink_contact for group in groupsList if not group.ignore_search for blink_contact in group.contacts if blink_contact.matchesURI(uri, exact_match))
        except StopIteration:
            return None

    @objc.python_method
    def getBonjourContactMatchingDisplayName(self, display_name):
        try:
            return next(blink_contact for blink_contact in self.bonjour_group.contacts if blink_contact.name.startswith(display_name))
        except StopIteration:
            return None

    @objc.python_method
    def getBonjourContactMatchingDeviceId(self, device_id, online_only=False):
        """The Bonjour row for a device id, or None.

        online_only is for callers that are about to build a route. The
        group now also holds rows for neighbours who are not on the network,
        restored from the messages we have with them, and those carry a
        placeholder address -- handed to a caller that dials it, a message
        meant for a neighbour would go to loopback instead of waiting for
        them. Callers that only want a name or a set of addresses leave it
        off, because for them the offline row is exactly the answer.
        """
        try:
            return next(blink_contact for blink_contact in self.bonjour_group.contacts
                        if blink_contact.id == device_id
                        and (not online_only or blink_contact.bonjour_neighbour is not None))
        except StopIteration:
            return None

    @objc.python_method
    def getBonjourContactMatchingUri(self, uri, online_only=False):
        """The Bonjour row for an address, or None.

        online_only as in getBonjourContactMatchingDeviceId: an offline row
        must never be the answer to "where do I send this".
        """
        candidates = [blink_contact for blink_contact in self.bonjour_group.contacts
                      if not online_only or blink_contact.bonjour_neighbour is not None]
        try:
            return next(blink_contact for blink_contact in candidates if blink_contact.uri == uri)
        except StopIteration:
            try:
                return next(blink_contact for blink_contact in candidates if uri in blink_contact.uri)
            except StopIteration:
                pass

        return None

    @objc.python_method
    def getFirstContactFromAllContactsGroupMatchingURI(self, uri, exact_match=False):
        try:
            return next(blink_contact for blink_contact in self.all_contacts_group.contacts if blink_contact.matchesURI(uri, exact_match))
        except StopIteration:
            return None

    @objc.python_method
    def getPresenceContactsMatchingURI(self, uri, exact_match=False):
        try:
            return list((blink_contact, group) for group in self.groupsList if group != self.online_contacts_group for blink_contact in group.contacts if isinstance(blink_contact, BlinkPresenceContact) and blink_contact.contact.presence.subscribe and blink_contact.matchesURI(uri, exact_match))
        except StopIteration:
            return None

    @objc.python_method
    def presencePolicyExistsForURI_(self, uri):
        uri = sip_prefix_pattern.sub('', uri)
        for policy in AddressbookManager().get_policies():
            if policy.uri == uri and policy.presence.policy != 'default':
                return True

        for contact in AddressbookManager().get_contacts():
            if contact.presence.policy != 'default':
                for address in contact.uris:
                    if address.uri == uri:
                        return True
        return False

    @objc.python_method
    def watcherExistsForURI_(self, uri):
        return False

    def checkContactBackup_(self, timer):
        now = datetime.datetime.now()
        for file in glob.glob('%s/*.pickle' % ApplicationData.get('contacts_backup')):
            try:
                backup_date = datetime.datetime.strptime(os.path.splitext(os.path.basename(file))[0], "%Y%m%d-%H%M%S")
            except ValueError:
                continue
            diff = now - backup_date
            if diff.days <= 7:
                break
            elif diff.days > 120:
                unlink(file)
        else:
            self.backup_contacts(silent=True)

    @objc.python_method
    def backup_contacts(self, silent=False):
        backup_contacts = []
        backup_groups = []

        for contact in AddressbookManager().get_contacts():
            backup_contact={
                'id'              : contact.id,
                'name'            : contact.name,
                'default_uri'     : contact.uris.default.uri if contact.uris.default is not None else None,
                'uris'            : list((uri.uri, uri.type) for uri in iter(contact.uris)),
                'preferred_media' : contact.preferred_media,
                'presence'        : {'policy': contact.presence.policy, 'subscribe': contact.presence.subscribe},
                'dialog'          : {'policy': contact.dialog.policy,   'subscribe': contact.dialog.subscribe},
                'icon'            : None
            }
            avatar = PresenceContactAvatar.from_contact(contact)
            if avatar is not DefaultUserAvatar():
                backup_contact['icon'] = encode_icon(avatar.icon)
            backup_contacts.append(backup_contact)

        for group in AddressbookManager().get_groups():
            contacts = list(contact.id for contact in group.contacts)
            backup_group = {
                'id'      : group.id,
                'name'    : group.name,
                'contacts': contacts
            }
            backup_groups.append(backup_group)

        backup_data = {"contacts":backup_contacts, "groups": backup_groups, "version": 2}
        filename = "contacts_backup/%s.pickle" % (datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
        storage_path = ApplicationData.get(filename)
        makedirs(os.path.dirname(storage_path))

        if backup_contacts or backup_groups:
            try:
                pickle.dump(backup_data, open(storage_path, "wb+"))
                if not silent:
                    NSRunAlertPanel(NSLocalizedString("Contacts Backup",  "Window title"), NSLocalizedString("%d contacts have been saved. You can restore them at a later time from Contacts/Restore menu.", "Label") % len(backup_contacts), NSLocalizedString("OK", "Button title"), None, None)
            except (IOError, pickle.PicklingError):
                pass
        else:
            if not silent:
                NSRunAlertPanel(NSLocalizedString("Contacts Backup", "Window title"), NSLocalizedString("There are no contacts available for backup.", "Label"), NSLocalizedString("OK", "Button title"), None, None)

    @objc.python_method
    def addContactForUri(self, uri, displayName=None):
        # Store a phone number BARE, in E.164, with type 'tel'.
        #
        # This is the auto-create the messaging path uses, and it was writing
        # the conversation key verbatim -- so an inbound message from
        # +3180081867@sylk.link created a contact at that address, while the
        # phone (and Blink's own call filing, HistoryManager.ensure_call_contact)
        # store the same number as "+3180081867". Two spellings, two contacts,
        # both pushed to the shared XCAP addressbook. canonical_pstn_uri returns
        # E.164 for a PSTN URI and leaves everything else alone, so a SIP
        # address is unaffected.
        account = AccountManager().default_account
        stored = canonical_pstn_uri(uri, account) or uri
        uri_type = 'tel' if pstn_e164(stored, account) else 'SIP'
        contact = Contact()
        contact.uris.add(ContactURI(uri=stored, type=uri_type))
        contact.name = displayName or stored
        contact.preferred_media = 'messages'
        contact.save()
        return contact

    @objc.python_method
    def restore_contacts(self, backup):
        restored_contacts = 0
        restored_groups = 0
        restored_contact_objs = {}
        contacts_for_group = {}
        filename = backup[0]

        try:
            with open(filename, 'rb') as f:
                data = pickle.load(f)
        except (IOError, pickle.UnpicklingError):
            return

        try:
            version = data['version']
        except KeyError:
            version = 1

        try:
            contacts = data['contacts']
        except (TypeError, KeyError):
            return

        if contacts:
            label = NSLocalizedString("This operation will restore %d contacts present in the backup taken at ", "Label") % len(data['contacts']) + backup[1] + ". " + NSLocalizedString("Newer contacts will be preserved.", "Label")
            ret = NSRunAlertPanel(NSLocalizedString("Contacts Restore", "Window title"), label, NSLocalizedString("Restore", "Button title"), NSLocalizedString("Cancel", "Button title"), None)

            if ret != NSAlertDefaultReturn:
                return

            seen_uri = {}
            addressbook_manager = AddressbookManager()
            with addressbook_manager.transaction():
                for backup_contact in contacts:
                    if version == 1:
                        try:
                            if backup_contact['uri'] in list(seen_uri.keys()):
                                continue
                            if self.hasContactMatchingURI(backup_contact['uri']):
                                continue
                            contact = Contact()
                            contact.uris.add(ContactURI(uri=backup_contact['uri'], type='sip'))
                            contact.name = backup_contact['name'] or ''
                            contact.preferred_media = backup_contact['preferred_media'] or 'messages'
                            contact.save()

                            icon = decode_icon(backup_contact['icon'])
                            if icon:
                                avatar = PresenceContactAvatar(icon)
                                avatar.path = os.path.join(avatar.base_path, '%s.tiff' % contact.id)
                                avatar.save()

                            self.removePolicyForContactURIs(contact)

                            group = backup_contact['group']
                            if group:
                                try:
                                    contacts = contacts_for_group[group]
                                except KeyError:
                                    contacts_for_group[group] = [contact]
                                else:
                                    contacts_for_group[group].append(contact)
                            restored_contacts += 1
                            seen_uri[backup_contact['uri']] = True
                        except DuplicateIDError:
                            pass
                        except Exception as e:
                            BlinkLogger().log_info("Contacts restore failed: %s" % e)
                    elif version == 2:
                        try:
                            contact = Contact(id=backup_contact['id'])
                            contact.name = backup_contact['name']
                            for uri in backup_contact['uris']:
                                contact_uri = ContactURI(uri=uri[0], type=uri[1])
                                contact.uris.add(contact_uri)
                                if backup_contact['default_uri'] == uri[0]:
                                    contact.uris.default = contact_uri
                            contact.preferred_media = backup_contact['preferred_media']
                            presence = backup_contact['presence']
                            dialog = backup_contact['dialog']
                            contact.presence.policy = presence['policy']
                            contact.presence.subscribe = presence['subscribe']
                            contact.dialog.policy = dialog['policy']
                            contact.dialog.subscribe = dialog['subscribe']
                            contact.save()

                            icon = decode_icon(backup_contact['icon'])
                            if icon:
                                avatar = PresenceContactAvatar(icon)
                                avatar.path = os.path.join(avatar.base_path, '%s.tiff' % contact.id)
                                avatar.save()

                            self.removePolicyForContactURIs(contact)

                            restored_contacts += 1
                        except DuplicateIDError:
                            pass
                        except Exception as e:
                            BlinkLogger().log_info("Contacts restore failed: %s" % e)
                        else:
                            restored_contact_objs[str(contact.id)] = contact
                if version == 1:
                    for key in list(contacts_for_group.keys()):
                        try:
                            group = next((group for group in addressbook_manager.get_groups() if group.name == key))
                        except StopIteration:
                            group = Group()
                            group.name = key
                            restored_groups += 1
                            group.contacts = contacts_for_group[key]
                        else:
                            for c in contacts_for_group[key]:
                                group.contacts.add(c)
                        group.save()
                elif version == 2:
                    for backup_group in data['groups']:
                        try:
                            group = Group(id=backup_group['id'])
                            group.name = backup_group['name']
                            restored_groups += 1
                        except DuplicateIDError:
                            group = addressbook_manager.get_group(backup_group['id'])
                        for id in backup_group['contacts']:
                            contact = None
                            try:
                                contact = restored_contact_objs[id]
                            except KeyError:
                                pass
                            try:
                                contact = addressbook_manager.get_contact(id)
                            except KeyError:
                                pass
                            if contact is not None:
                                group.contacts.add(contact)
                                contact.save()
                        group.save()

        panel_text = ''
        if not restored_contacts:
            panel_text += NSLocalizedString("All contacts from the backup were already present. ", "Label")
        elif restored_contacts == 1:
            panel_text += NSLocalizedString("One contact has been restored. ", "Label")
        else:
            panel_text += NSLocalizedString("%d contacts have been restored. ", "Label") % restored_contacts

        if not restored_groups:
            panel_text += NSLocalizedString("All groups from the backup were already present. ", "Label")
        elif restored_groups == 1:
            panel_text += NSLocalizedString("One group has been restored. ", "Label")
        else:
            panel_text += NSLocalizedString("%d groups have been restored. ", "Label") % restored_groups

        NSRunAlertPanel(NSLocalizedString("Contacts Restore", "Window title"), panel_text , NSLocalizedString("OK", "Button title"), None, None)

    @objc.python_method
    def renderPendingWatchersGroupIfNecessary(self, bring_in_focus=False):
        added = False
        if self.pending_watchers_group.contacts:
            if self.pending_watchers_group not in self.groupsList:
                self.groupsList.insert(0, self.pending_watchers_group)
                self.saveGroupPosition()
                added = True

            if bring_in_focus:
                index = self.groupsList.index(self.pending_watchers_group)
                if index:
                    self.groupsList.remove(self.pending_watchers_group)
                    self.groupsList.insert(0, self.pending_watchers_group)
                    self.saveGroupPosition()
                    added = True

                if not self.pending_watchers_group.group.expanded:
                    self.pending_watchers_group.group.expanded = True
                    self.pending_watchers_group.group.save()
                self.contactOutline.scrollRowToVisible_(0)

            self.pending_watchers_group.sortContacts()
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self if added else self.pending_watchers_group)
        elif self.pending_watchers_group in self.groupsList:
            self.groupsList.remove(self.pending_watchers_group)
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def addPendingWatchers(self):
        for watcher_dict in self.pending_watchers_map.values():
            for watcher in list(watcher_dict.values()):
                if not self.presencePolicyExistsForURI_(watcher.sipuri):
                    uri = sip_prefix_pattern.sub('', watcher.sipuri)
                    try:
                        gui_watcher = next(contact for contact in self.pending_watchers_group.contacts if contact.uri == uri)
                    except StopIteration:
                        gui_watcher = BlinkPendingWatcher(watcher)
                        self.pending_watchers_group.contacts.append(gui_watcher)
                        self.pending_watchers_group.sortContacts()
        self.renderPendingWatchersGroupIfNecessary()

    @objc.python_method
    def reload_history_groups(self, force_reload=False):
        if not NSApp.delegate().history_enabled:
            return

    @objc.python_method
    @run_in_thread('file-io')
    def _atomic_update(self, save=(), delete=()):
        with AddressbookManager.transaction():
            [item.save() for item in save]
            [item.delete() for item in delete]

    @objc.python_method
    def getBlinkContactsForName(self, name):
        return (blink_contact for blink_contact in self.all_contacts_group.contacts if blink_contact.name == name)

    @objc.python_method
    def getBlinkContactsForURI(self, uri, exact_match=False):
        return (blink_contact for blink_contact in self.all_contacts_group.contacts if blink_contact.matchesURI(uri, exact_match))

    @objc.python_method
    def getBlinkGroupsForBlinkContact(self, blink_contact):
        allowed_groups = [group for group in self.groupsList if group.add_contact_allowed]
        if not isinstance(blink_contact, BlinkPresenceContact):
            return [group for group in allowed_groups if blink_contact in group.contacts]
        else:
            return [group for group in allowed_groups if blink_contact.contact in (item.contact for item in group.contacts if isinstance(item, BlinkPresenceContact))]

    @objc.python_method
    def getBlinkContactsAndGroupsForURI(self, uri):
        main_contacts = []
        other_contacts = []
        # Every group that holds address book contacts, not only the ones a contact may be
        # added to: Messages and Deleted are filled by the application, and their rows
        # still show presence.
        allowed_groups = [group for group in self.allGroupsList
                          if group.add_contact_allowed or isinstance(group, (AllContactsBlinkGroup, UnreadBlinkGroup))
                          or not isinstance(group, VirtualBlinkGroup)]
        for group in allowed_groups:
            for blink_contact in group.contacts:
                if not isinstance(blink_contact, BlinkPresenceContact):
                    continue

                if blink_contact.matchesURI(uri, True):
                    if isinstance(blink_contact, AllContactsBlinkGroupBlinkPresenceContact):
                        main_contacts.append(blink_contact)
                    else:
                        other_contacts.append((blink_contact, group))

        return (main_contacts, other_contacts)

    @objc.python_method
    def saveGroupPosition(self):
        # save groups position
        addressbook_manager = AddressbookManager()
        vg_manager = VirtualGroupsManager()
        with addressbook_manager.transaction():
            for group in addressbook_manager.get_groups()+vg_manager.get_groups():
                try:
                    blink_group = next(grp for grp in self.groupsList if grp.group == group)
                except StopIteration:
                    group.position = None
                    group.save()
                else:
                    if group.position != self.groupsList.index(blink_group):
                        group.position = self.groupsList.index(blink_group)
                        group.save()

    # Test numbers: the SylkServer configuration's testNumbers ([{name, uri}])
    # of each enabled account, as contacts in the Test group, as Sylk Mobile
    # does. Only once an account's addressbook has been fetched and settled,
    # and once per number: what the user then deletes, moves or renames stays
    # so (test_numbers.json); nothing is removed when the server drops one.
    TEST_NUMBERS_FILE = 'test_numbers.json'
    # for an account whose domain publishes no SylkServer configuration
    FALLBACK_TEST_NUMBERS = [{'name': 'Test Call', 'uri': 'echo@conference.sip2sip.info'},
                             {'name': 'Test Conference', 'uri': 'test@conference.sip2sip.info'}]
    _test_numbers_pending = set()

    @objc.python_method
    def _addedTestNumbers(self):
        try:
            with open(ApplicationData.get(self.TEST_NUMBERS_FILE), encoding='utf-8') as f:
                return set(json.load(f))
        except (OSError, ValueError, TypeError):
            return set()

    @objc.python_method
    def _saveAddedTestNumbers(self, numbers):
        path = ApplicationData.get(self.TEST_NUMBERS_FILE)
        try:
            with open(path + '.tmp', 'w', encoding='utf-8') as f:
                json.dump(sorted(numbers), f)
            os.replace(path + '.tmp', path)
        except OSError as e:
            BlinkLogger().log_warning('[ab] Cannot write %s: %s' % (path, e))

    @objc.python_method
    def _NH_SylkServerConfigurationDidChange(self, notification):
        self.fileTestNumbers()

    @objc.python_method
    def fileTestNumbers(self):
        from HistoryManager import addressbook_ready
        from SylkDiscovery import test_numbers
        from SMSWindowManager import SMSWindowManager
        sms = SMSWindowManager()
        entries = {}        # canonical uri: (uri, name)
        for account in AccountManager().get_accounts():
            if account is BonjourAccount() or not account.enabled:
                continue
            if not addressbook_ready(account):
                continue    # filed after its addressbook has settled: the server may already have them
            numbers = test_numbers(account)
            if numbers is None:
                numbers = self.FALLBACK_TEST_NUMBERS
            for entry in numbers:
                uri = str(entry.get('uri') or '').strip() if isinstance(entry, dict) else ''
                if not uri:
                    continue
                uri = re.sub('^sips?:', '', uri)
                key = sms._canonical_uri(uri) or uri
                entries.setdefault(key, (uri, str(entry.get('name') or '').strip()))
        added = self._addedTestNumbers()
        entries = {key: value for key, value in entries.items() if key not in added and key not in self._test_numbers_pending}
        if not entries:
            return 0
        # two calls close together (a settle, a configuration change) must not both create them
        self._test_numbers_pending.update(entries)
        try:
            self._writeTestNumbers(sms, entries, added)
        except Exception as e:
            BlinkLogger().log_error('[ab] Cannot file the test numbers: %s' % e)
        finally:
            self._test_numbers_pending.difference_update(entries)
        return len(entries)

    @objc.python_method
    def _testGroup(self):
        """The Test group, whoever made it: Blink's ('test'), or another client's by kind or name."""
        groups = list(AddressbookManager().get_groups())
        for test in (lambda group: group.id == 'test',
                     lambda group: str(getattr(group, 'kind', '') or '').lower() == 'test',
                     lambda group: str(group.name or '').strip().lower() == 'test'):
            group = next((group for group in groups if test(group)), None)
            if group is not None:
                return group
        return None

    @objc.python_method
    def _writeTestNumbers(self, sms, entries, added):
        """Only what the addressbook as fetched from the server does not have is
        created: a number some contact already has is filed into Test (and named,
        if it has no name). Contacts in Deleted or Blocked are left alone."""
        from HistoryManager import BLOCKED_GROUP_KIND, BLOCKED_GROUP_NAME, BLOCKED_GROUP_ID, _find_group
        set_aside = set()
        for group in (_find_group('deleted', 'Deleted', DELETED_GROUP_ID),
                      _find_group(BLOCKED_GROUP_KIND, BLOCKED_GROUP_NAME, BLOCKED_GROUP_ID)):
            if group is not None:
                set_aside |= {member.id for member in group.contacts}
        group = self._testGroup()
        if group is None:
            group = Group(id='test')
            group.name = 'Test'
            group.expanded = True
        members = {member.id for member in group.contacts}
        created, filed, named = [], [], []
        modified = []
        for key, (uri, name) in sorted(entries.items()):
            contact = sms._findContactByCanonicalURI(uri)
            if contact is not None and contact.id in set_aside:
                continue
            if contact is None:
                contact = Contact()
                contact.name = name or uri
                contact.preferred_media = 'messages'
                contact.uris = [ContactURI(uri=uri, type='sip')]
                icon_path = NSBundle.mainBundle().pathForImageResource_("%s.tiff" % uri)
                if icon_path:
                    try:
                        avatar = PresenceContactAvatar(NSImage.alloc().initWithContentsOfFile_(icon_path))
                        avatar.path = os.path.join(avatar.base_path, '%s.tiff' % contact.id)
                        avatar.save()
                    except Exception:
                        pass
                modified.append(contact)
                created.append('%s <%s>' % (contact.name, uri))
            elif not contact.name and name:
                contact.name = name
                modified.append(contact)
                named.append('%s <%s>' % (name, uri))
            if contact.id not in members:
                group.contacts.add(contact)
                members.add(contact.id)
                filed.append(contact.name or uri)
        if created or filed or named:
            # one XCAP update: the new contacts and the group listing them
            self._atomic_update(save=modified + ([group] if (created or filed) else []))
        self._saveAddedTestNumbers(added | set(entries))
        if created:
            BlinkLogger().log_info('[ab] Test numbers: created %s' % ', '.join(created))
        if filed:
            BlinkLogger().log_info('[ab] Test numbers: filed into Test %s' % ', '.join(filed))
        if named:
            BlinkLogger().log_info('[ab] Test numbers: named %s' % ', '.join(named))

    @property
    def visibleGroupsList(self):
        # The Unread group is always the first, while it has rows. It is on
        # display only: groupsList is what the user orders and what is saved.
        groups = self.listedGroupsList
        if groups is self.groupsList and len(groups) > 0:
            return self.allGroupsList
        return groups

    @property
    def listedGroupsList(self):
        # Display-only filter: when the Bonjour account is the selected
        # (default) account and HIDE_OTHER_GROUPS_FOR_BONJOUR_ACCOUNT is set,
        # only the Bonjour Neighbours group is shown. Flip the flag at the top
        # of this module to get all groups back.
        if not HIDE_OTHER_GROUPS_FOR_BONJOUR_ACCOUNT:
            return self.groupsList

        if not self.bonjourAccountIsSelected():
            return self.groupsList

        if self.bonjour_group not in self.groupsList:
            # Bonjour account not activated yet, nothing to show for it
            return self.groupsList

        return [self.bonjour_group]

    # The rows of the Unread group are second rows of contacts that are elsewhere
    # in the list: an outline view cannot show one object under two groups. New
    # ones are shown at once. A row goes a moment after its messages were read,
    # not under the second click of a double-click. When it is the selected one,
    # the selection goes to the contact's row in Messages; the conversation in
    # the message pane stays as it is.
    UNREAD_UPDATE_DELAY = 0.7
    _unread_update_timer = None
    # True while the Unread rows change: the selection moves with them, which
    # is not the user selecting another contact (contactSelectionChanged_)
    updating_unread_rows = False

    @objc.python_method
    @run_in_gui_thread
    def scheduleUnreadUpdate(self):
        if self.updating_unread_rows:
            return
        if self._unread_update_timer is not None:
            self._unread_update_timer.invalidate()
        delay = max(self.UNREAD_UPDATE_DELAY, NSEvent.doubleClickInterval() + 0.2)
        # the default run loop mode: not while a menu, a drag or a modal panel is up
        self._unread_update_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(delay, self, "unreadUpdateTimer:", None, False)

    def unreadUpdateTimer_(self, timer):
        self._unread_update_timer = None
        try:
            self.updateUnreadRows(remove=True, add_unknown=True)
        except Exception:
            log_gui_exception('the Unread group')

    @objc.python_method
    def conversationKeysForRow(self, row):
        """The conversations a row stands for: all of its addresses, and the
        instance id of a Bonjour neighbour."""
        from SMSWindowManager import SMSWindowManager
        canonical = SMSWindowManager()._canonical_uri
        keys = set(canonical(str(uri.uri)) for uri in getattr(row, 'uris', ()) if uri.uri)
        identifier = getattr(row, 'id', None)
        if identifier and '@' not in str(identifier):
            keys.add(canonical(str(identifier)))
        keys.discard('')
        return keys

    @objc.python_method
    def _groupsWithContactRows(self):
        # Messages first: its row is the one a contact is opened by
        groups = [group for group in self.groupsList
                  if group is not self.online_contacts_group and not group.isDeletedGroup()]
        return sorted(groups, key=lambda group: not group.isMessagesGroup())

    @objc.python_method
    def _otherRows(self, item):
        """The rows the contact of an Unread row has in the other groups."""
        for group in self._groupsWithContactRows():
            for row in group.contacts:
                if isinstance(item, BonjourBlinkContact):
                    same = isinstance(row, BonjourBlinkContact) and row.id == item.id
                else:
                    same = (isinstance(item, BlinkPresenceContact) and isinstance(row, BlinkPresenceContact)
                            and row.contact is item.contact)
                if same and not self.isHiddenAsDeleted(row):
                    yield row

    @objc.python_method
    def listedRow(self, item):
        """The row to act on for a row on display: for one of the Unread group,
        which goes as soon as it is read, the row the same contact has in
        Messages, else in the first group that has it."""
        if item is None or not any(item is row for row in self.unread_group.contacts):
            return item
        return next(self._otherRows(item), item)

    @objc.python_method
    def unreadRowForKey(self, key):
        return next((row for row in self.unread_group.contacts if key in self.conversationKeysForRow(row)), None)

    @objc.python_method
    def _unreadConversations(self, shown, add_unknown):
        """{identity: (row in another group or None, conversation key, unread
        messages)} for the Unread group: the contact of every conversation the
        Dock badge counts. A conversation no contact has gets a row for this
        device only, if there is one in shown already or with add_unknown (its
        contact may be on its way)."""
        from SMSWindowManager import SMSWindowManager
        counts = SMSWindowManager().countedUnreadCounts()      # not those in Deleted or Blocked
        conversations = {}
        if not counts:
            return conversations
        found = {}
        missing = set(counts)
        for group in self._groupsWithContactRows():
            if not missing:
                break
            for row in group.contacts:
                if not isinstance(row, (BlinkPresenceContact, BonjourBlinkContact)) or self.isHiddenAsDeleted(row):
                    continue
                for key in self.conversationKeysForRow(row) & missing:
                    found[key] = row
                    missing.discard(key)
        for key, count in counts.items():
            row = found.get(key)
            if isinstance(row, BonjourBlinkContact):
                identity = ('bonjour', row.id)
            elif row is not None:
                identity = ('contact', id(row.contact))
            else:
                identity = ('address', key)
                if identity not in shown:
                    if not add_unknown or not NSApp.delegate().contactsWindowController.ready:
                        continue
                    if '@' not in key and not pstn_e164(key, AccountManager().default_account):
                        continue        # not an address a conversation can be opened on
            known = conversations.get(identity)
            conversations[identity] = (row, key, count + (known[2] if known is not None else 0))
        return conversations

    @objc.python_method
    def _newUnreadRow(self, identity, source, key):
        if source is None:
            other = self.getFirstContactMatchingURI(key)        # the system address book may know the name
            row = SearchResultContact(key, name=getattr(other, 'name', None) or key)
        elif isinstance(source, BonjourBlinkContact):
            row = BonjourBlinkContact(source.aor, source.bonjour_neighbour, source.id, name=source.name)
            self._copyBonjourRow(source, row)
        else:
            row = BlinkPresenceContact(source.contact)
            row.clone_presence_state(other=source)
        row.unread_identity = identity
        return row

    @objc.python_method
    def _copyBonjourRow(self, source, row):
        """Bring the Unread row of a neighbour up to date; whether it changed."""
        changed = False
        if str(row.aor) != str(source.aor):
            row.update_uri(source.aor)
            changed = True
        for name in ('bonjour_neighbour', 'name', 'detail', 'presence_state'):
            value = getattr(source, name)
            if getattr(row, name) != value:
                setattr(row, name, value)
                changed = True
        return changed

    @objc.python_method
    @run_in_gui_thread
    def updateUnreadRows(self, remove=False, add_unknown=False):
        """Bring the Unread group up to date; rows that no longer belong go only
        with remove. No notification is posted: no contact comes or goes with
        these rows."""
        outline = self.contactOutline
        if outline is None or self.updating_unread_rows or len(self.groupsList) == 0:
            return
        if NSEvent.pressedMouseButtons():
            self.scheduleUnreadUpdate()     # a click or a drag is going on
            return
        self.updating_unread_rows = True
        try:
            self._updateUnreadRows(outline, remove, add_unknown)
        finally:
            self.updating_unread_rows = False

    @objc.python_method
    def _updateUnreadRows(self, outline, remove, add_unknown):
        group = self.unread_group
        before = list(group.contacts)
        shown = dict((row.unread_identity, row) for row in before)
        conversations = self._unreadConversations(shown, add_unknown)

        changed = False
        for identity, (source, key, count) in conversations.items():
            row = shown.get(identity)
            if row is None:
                group.contacts.append(self._newUnreadRow(identity, source, key))
                changed = True
            elif isinstance(row, BonjourBlinkContact) and self._copyBonjourRow(source, row):
                changed = True

        removed = []
        if remove:
            selected = []
            rows = outline.selectedRowIndexes()
            index = rows.firstIndex()
            while index != NSNotFound:
                selected.append(outline.itemAtRow_(index))
                index = rows.indexGreaterThanIndex_(index)
            for row in before:
                if row.unread_identity in conversations:
                    continue
                if any(row is item for item in selected):
                    # one of several selected rows, or the only one on display
                    # for its contact, stays until the selection changes
                    if len(selected) > 1 or not self._selectOtherRow(outline, row):
                        continue
                removed.append(row)
            if removed:
                group.contacts = [row for row in group.contacts if not any(row is item for item in removed)]
                changed = True

        total = sum(count for source, key, count in conversations.values())
        total_changed = total != group.unread_total
        group.unread_total = total
        group.sortContacts()

        controller = NSApp.delegate().contactsWindowController
        if bool(before) != bool(group.contacts):
            controller.refreshContactsList()            # the group itself comes or goes
            BlinkLogger().log_debug('[contacts] Unread group %s' % ('shown' if group.contacts else 'hidden'))
        elif changed:
            controller.refreshContactsList(group)
        elif total_changed and group.contacts:
            outline.reloadItem_reloadChildren_(group, False)
        for row in removed:
            row.destroy()

    @objc.python_method
    def _selectOtherRow(self, outline, item):
        """Move the selection from an Unread row to the row the same contact has
        in Messages, else in the first group on display that has it; False if
        there is none. The list does not scroll to it, so what is left in
        Unread stays in sight."""
        for row in self._otherRows(item):
            index = outline.rowForItem_(row)
            if index >= 0:
                outline.selectRowIndexes_byExtendingSelection_(NSIndexSet.indexSetWithIndex_(index), False)
                return True
        return False

    @objc.python_method
    def bonjourAccountIsSelected(self):
        try:
            return AccountManager().default_account is BonjourAccount()
        except Exception:
            # Account manager not started yet
            return False

    @objc.python_method
    def moveBonjourGroupFirst(self):
        if self.bonjour_group in self.groupsList:
            if self.groupsList.index(self.bonjour_group) == 0:
                return
            self.bonjour_group.original_position = self.groupsList.index(self.bonjour_group)
            self.groupsList.remove(self.bonjour_group)
            self.groupsList.insert(0, self.bonjour_group)
            self.saveGroupPosition()

    @objc.python_method
    def moveBonjourGroupLast(self):
        # Demote the Bonjour Neighbours group to the end of the list. Used when
        # a non-Bonjour account is selected: the group stays visible but is no
        # longer in the way of the groups that matter for that account.
        if self.bonjour_group in self.groupsList:
            if self.groupsList.index(self.bonjour_group) == len(self.groupsList) - 1:
                return
            self.bonjour_group.original_position = self.groupsList.index(self.bonjour_group)
            self.groupsList.remove(self.bonjour_group)
            self.groupsList.append(self.bonjour_group)
            self.saveGroupPosition()

    @objc.python_method
    def positionBonjourGroup(self):
        # Keep the Bonjour group where the currently selected account wants it:
        # first for the Bonjour account, last for any other account.
        if self.bonjourAccountIsSelected():
            self.moveBonjourGroupFirst()
        else:
            self.moveBonjourGroupLast()

    @objc.python_method
    def restoreBonjourGroupPosition(self):
        if self.bonjour_group in self.groupsList:
            self.groupsList.remove(self.bonjour_group)
            self.groupsList.insert(self.bonjour_group.original_position or 0, self.bonjour_group)
            self.saveGroupPosition()

    @objc.python_method
    def removeContactFromGroups(self, blink_contact, blink_groups):
        blink_groups = list(blink_groups)
        blocked = [blink_group for blink_group in blink_groups if self.isBlockedBlinkGroup(blink_group)]
        if blocked:
            blink_groups = [blink_group for blink_group in blink_groups if blink_group not in blocked]
            if self.confirmUnblock([blink_contact]):
                unblock_contacts([blink_contact.contact])
        for blink_group in blink_groups:
            blink_group.group.contacts.remove(blink_contact.contact)
            blink_group.group.save()

    @objc.python_method
    def isBlockedBlinkGroup(self, blink_group):
        try:
            from HistoryManager import _blocked_group
            blocked = _blocked_group()
            return blocked is not None and getattr(getattr(blink_group, 'group', None), 'id', None) == blocked.id
        except Exception:
            return False

    @objc.python_method
    def confirmUnblock(self, blink_contacts):
        """Unblock only once the user said so: their calls and messages get through again."""
        names = [getattr(blink_contact, 'name', None) or str(getattr(blink_contact, 'uri', '')) for blink_contact in blink_contacts]
        if len(names) == 1:
            question = NSLocalizedString("Unblock %s?", "Label") % names[0]
        else:
            question = NSLocalizedString("Unblock %d contacts?", "Label") % len(names)
        message = '%s\n\n%s' % (question, NSLocalizedString(
            "Their calls and messages will reach you again, on all your devices, "
            "and they will see your presence.", "Label"))
        message = re.sub("%", "%%", message)
        # Cancel is the default button: Return does not unblock
        ret = NSRunAlertPanel(NSLocalizedString("Unblock", "Window title"), message,
                              NSLocalizedString("Cancel", "Button title"), NSLocalizedString("Unblock", "Button title"), None)
        return ret == NSAlertAlternateReturn

    @objc.python_method
    def removeContactFromBlinkGroups(self, contact, groups):
        for group in groups:
            try:
                blink_contact = next(blink_contact for blink_contact in group.contacts if blink_contact.contact == contact)
            except StopIteration:
                pass
            else:
                group.contacts.remove(blink_contact)
                blink_contact.destroy()
                group.sortContacts()

    @objc.python_method
    def removePolicyForContactURIs(self, contact):
        addressbook_manager = AddressbookManager()
        # remove any policies for the same uris
        for policy_contact in addressbook_manager.get_policies():
            for address in contact.uris:
                if policy_contact.uri == address.uri:
                    policy_contact.delete()

    @objc.python_method
    def addBlockedPolicyForContactURIs(self, contact):
        addressbook_manager = AddressbookManager()
        for address in contact.uris:
            if '@' not in address.uri:
                continue

            try:
                policy_contact = next((policy_contact for policy_contact in addressbook_manager.get_policies() if policy_contact.uri == address.uri))
            except StopIteration:
                policy_contact = Policy()
                policy_contact.uri = address.uri
                policy_contact.name = contact.name
                policy_contact.presence.policy = 'block'
                policy_contact.dialog.policy = 'block'
                policy_contact.save()
            else:
                policy_contact.presence.policy = 'block'
                policy_contact.dialog.policy = 'block'
                policy_contact.save()

    @objc.python_method
    def addGroup(self):
        controller = AddGroupController()
        name = controller.runModal()
        if not name:
            return
        group = Group()
        group.name = name
        group.expanded = True
        group.position = max(len(self.groupsList)-1, 0)
        group.save()

    @objc.python_method
    def editGroup(self, blink_group):
        controller = AddGroupController()
        name = controller.runModalForRename_(blink_group.name)
        if not name or name == blink_group.name:
            return
        blink_group.group.name = name
        blink_group.group.save()

    @objc.python_method
    def addGroupsForContact(self, contact, groups):
        addressbook_manager = AddressbookManager()
        with addressbook_manager.transaction():
            for blink_group in groups:
                blink_group.group.contacts.add(contact)
                blink_group.group.save()

    @objc.python_method
    def addContact(self, uris=[], group=None, name=None):
        controller = AddContactController(uris, name=name, group=group)
        new_contact = controller.runModal()

        if not new_contact:
            return False

        addressbook_manager = AddressbookManager()
        with addressbook_manager.transaction():
            contact = Contact()
            contact.name = new_contact['name']
            contact.organization = new_contact['organization']
            contact.uris = new_contact['uris']
            contact.auto_answer = new_contact['auto_answer']
            contact.uris.default = new_contact['default_uri']
            contact.preferred_media = new_contact['preferred_media']
            if 'stereo' in new_contact:
                contact.stereo = new_contact['stereo']
            contact.presence.policy = new_contact['subscriptions']['presence']['policy']
            contact.presence.subscribe = new_contact['subscriptions']['presence']['subscribe']
            contact.dialog.policy = new_contact['subscriptions']['dialog']['policy']
            contact.dialog.subscribe = new_contact['subscriptions']['dialog']['subscribe']

            icon = new_contact['icon']
            upload = False
            if icon is not None and icon is not DefaultUserAvatar().icon and new_contact.get('icon_changed', True):
                avatar = PresenceContactAvatar(icon)
                avatar.path = avatar.path_for_contact(contact)
                avatar.save()
                contact.icon_info.url = None
                contact.icon_info.etag = None
                contact.icon_info.local = True
                upload = self._avatarStorageAvailable(contact)
                contact.avatar_pending = upload

            contact.save()

            self.removePolicyForContactURIs(contact)
            self.addGroupsForContact(contact, new_contact['groups'] or [])
            refile_contact_by_addresses(contact, [])

        if upload:
            from AccountStorage import AccountStorage
            AccountStorage().upload_avatar(contact, icon, reason='set in the contact editor')

        return True

    @objc.python_method
    def _avatarStorageAvailable(self, contact):
        """Whether a new picture of this contact goes to account storage."""
        try:
            from AccountStorage import storage_account, valid_name
            return storage_account() is not None and valid_name(contact.id)
        except Exception as e:
            BlinkLogger().log_error('[avatar] Cannot tell whether account storage is available: %s' % e)
            return False

    @objc.python_method
    def editContact(self, item):
        if not item:
            return

        if isinstance(item, SystemAddressBookBlinkContact):
            url = "addressbook://"+item.id
            NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(url))
            return

        if not item.editable:
            return

        controller = EditContactController(item)
        new_contact = controller.runModal()
        if not new_contact:
            return

        # A contact in Deleted keeps its groups and its presence subscription
        # (none) until it is restored; the editor does not offer them.
        from SMSWindowManager import SMSWindowManager
        deleted = SMSWindowManager()._isInDeletedGroup(item.contact)

        addressbook_manager = AddressbookManager()
        with addressbook_manager.transaction():
            contact = item.contact
            # Tel and Conference follow the edit (refile_contact_by_addresses)
            old_addresses = [str(uri.uri) for uri in contact.uris]
            contact.name = new_contact['name']
            contact.organization = new_contact['organization']
            contact.uris = new_contact['uris']
            contact.auto_answer = new_contact['auto_answer']
            contact.uris.default = new_contact['default_uri']
            contact.preferred_media = new_contact['preferred_media']
            contact.presence.policy = new_contact['subscriptions']['presence']['policy']
            if not deleted:
                contact.presence.subscribe = new_contact['subscriptions']['presence']['subscribe']
            contact.dialog.policy = new_contact['subscriptions']['dialog']['policy']
            contact.dialog.subscribe = new_contact['subscriptions']['dialog']['subscribe']

            icon = new_contact['icon']
            upload = False
            remove_stored = False
            # Only a picture the user chose or cleared in the well counts.
            # Telling it from the picture already shown by object identity
            # could take the contact's presence icon for a new picture of
            # the user's, and upload it -- presence icons never go to the
            # server.
            if new_contact.get('icon_changed', icon is None and item.avatar is not DefaultUserAvatar() or icon is not item.avatar.icon):
                item.avatar.delete()
                contact.icon_info.url = None
                contact.icon_info.etag = None
                if icon is not None:
                    avatar = PresenceContactAvatar(icon)
                    avatar.path = avatar.path_for_contact(contact)
                    avatar.save()
                    contact.icon_info.local = True
                    # Uploaded under the contact's id once the transaction
                    # is out; shown from the local file until then.
                    upload = self._avatarStorageAvailable(contact)
                    contact.avatar_pending = upload
                    contact.avatar_delete_pending = False
                else:
                    contact.icon_info.local = False
                    unlink(PresenceContactAvatar.path_for_contact(contact))
                    contact.avatar_pending = False
                    remove_stored = self._avatarStorageAvailable(contact)
                    contact.avatar_delete_pending = remove_stored

            if 'no_mediaproxy' in new_contact:
                contact.no_mediaproxy = new_contact['no_mediaproxy']
            if 'stereo' in new_contact:
                contact.stereo = new_contact['stereo']

            contact.save()

            self.removePolicyForContactURIs(contact)

            if not deleted:
                old_groups = set(self.getBlinkGroupsForBlinkContact(item))
                new_groups = set(new_contact['groups'])
                self.removeContactFromGroups(item, old_groups - new_groups)
                self.addGroupsForContact(contact, new_groups)
                refile_contact_by_addresses(contact, old_addresses)

        if upload or remove_stored:
            from AccountStorage import AccountStorage
            if upload:
                AccountStorage().upload_avatar(contact, icon, reason='set in the contact editor')
            else:
                AccountStorage().remove_avatar(contact)

    @objc.python_method
    def deleteDuplicateContacts(self, blink_contacts, selected_item=None):
        BlinkLogger().log_info('Will delete %d contacts' % (len(blink_contacts) - 1))
        addressbook_manager = AddressbookManager()
        with addressbook_manager.transaction():
            for blink_contact in blink_contacts:
                if not blink_contact.deletable:
                    continue
                if blink_contact.contact.id == selected_item.contact.id:
                    continue
                BlinkLogger().log_info('Delete contact %s' % blink_contact.contact.id)
                blink_contact.contact.delete()
        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def deleteContact(self, blink_contact):
        self.deleteContacts([blink_contact])

    @objc.python_method
    def _addressbookContacts(self, blink_contacts):
        """The distinct address book contacts behind a set of rows."""
        contacts = []
        seen = set()
        for blink_contact in blink_contacts:
            if not getattr(blink_contact, 'deletable', False):
                continue
            contact = getattr(blink_contact, 'contact', None)
            if not isinstance(contact, Contact) or contact.id in seen:
                continue
            seen.add(contact.id)
            contacts.append((blink_contact, contact))
        return contacts

    @objc.python_method
    def _sharedContactKeys(self, contacts):
        """{conversation key: [names of the other contacts listing it]} for the
        addresses of these contacts that a contact not among them lists too.
        Raises when the address book cannot be read."""
        from SMSWindowManager import SMSWindowManager
        manager = SMSWindowManager()
        going = set(c.id for c in contacts)
        neighbours = manager._bonjourConversationKeys()
        owners = {}
        for other in AddressbookManager().get_contacts():
            if other.id in going:
                continue
            name = other.name or other.id
            for key in manager._contactURIKeys(other):
                owners.setdefault(key, set()).add(name)
        shared = {}
        for contact in contacts:
            for key in manager._contactURIKeys(contact):
                if key in owners and key not in neighbours and key not in shared:
                    shared[key] = sorted(owners[key])
        return shared

    @objc.python_method
    def _contactKeys(self, contact):
        from SMSWindowManager import SMSWindowManager
        return SMSWindowManager()._contactURIKeys(contact)

    @objc.python_method
    def _messageCountsForKeys(self, going, shared):
        """(messages of the going addresses, messages of the shared ones), the
        hidden ones included, or None when the history does not answer."""
        from PGPDecryptor import _wait
        from SMSWindowManager import SMSWindowManager
        history = SMSWindowManager().history

        def spellings(keys):
            result = set()
            for key in keys:
                result.add(key)
                try:
                    result.update(pstn_uri_spellings_for_accounts(key))
                except Exception:
                    pass
            return sorted(result)
        try:
            going_count = _wait(history.count_conversation_messages(spellings(set(going))), timeout=5) if going else 0
            shared_count = _wait(history.count_conversation_messages(spellings(set(shared))), timeout=5) if shared else 0
        except Exception as e:
            BlinkLogger().log_error('[trash] Cannot count the messages of the contacts: %s' % e)
            return None
        return int(going_count or 0), int(shared_count or 0)

    @objc.python_method
    def _askAboutSharedMessages(self, title, message, shared, warning=False):
        """Some addresses of the contacts being deleted are also listed by other
        contacts: their conversation is the other contacts' too, so ask.
        Returns None (cancelled), False (delete the contact only, those
        conversations stay) or True (delete their messages as well)."""
        from AppKit import NSAlert, NSAlertFirstButtonReturn, NSAlertSecondButtonReturn
        try:
            from AppKit import NSAlertStyleWarning as warning_style, NSAlertStyleInformational as info_style
        except ImportError:
            from AppKit import NSWarningAlertStyle as warning_style, NSInformationalAlertStyle as info_style
        listed = '\n'.join('%s  (%s)' % (key, ', '.join(names)) for key, names in shared.items())
        details = '%s\n%s\n\n%s' % (
            NSLocalizedString("These addresses are also in other contacts:", "Label"), listed,
            NSLocalizedString("Delete only the contact and keep the messages of these addresses "
                              "for the other contacts, or delete those messages as well?", "Label"))
        alert = NSAlert.alloc().init()
        alert.setAlertStyle_(warning_style if warning else info_style)
        alert.setMessageText_(title)
        alert.setInformativeText_('%s\n\n%s' % (message, details))
        alert.addButtonWithTitle_(NSLocalizedString("Delete Contact Only", "Button title"))
        alert.addButtonWithTitle_(NSLocalizedString("Delete Contact and Messages", "Button title"))
        alert.addButtonWithTitle_(NSLocalizedString("Cancel", "Button title"))
        ret = alert.runModal()
        if ret == NSAlertFirstButtonReturn:
            return False
        if ret == NSAlertSecondButtonReturn:
            return True
        return None

    @objc.python_method
    def deleteContacts(self, blink_contacts):
        """Stage 1 of Sylk Mobile's delete: move the contacts to Deleted.

        Their messages are marked deleted and hidden, the files stay on
        disc, XCAP keeps the contact and nothing is sent to the server or
        the other devices. Delete Permanently from inside Deleted is what
        destroys anything (expungeContacts).
        """
        pairs = self._addressbookContacts(blink_contacts)
        if not pairs:
            return
        names = [b.name if len(b.name) else str(b.uri) for b, c in pairs]
        if len(pairs) == 1:
            title = NSLocalizedString("Delete Contact", "Window title")
            question = NSLocalizedString("Move '%s' to the Deleted group?", "Label") % names[0]
        else:
            title = NSLocalizedString("Delete Contacts", "Window title")
            question = NSLocalizedString("Move %d contacts to the Deleted group?", "Label") % len(pairs)
            listed = '\n'.join(names[:10])
            if len(names) > 10:
                listed += '\n' + NSLocalizedString("and %d more", "Label") % (len(names) - 10)
            question = '%s\n\n%s' % (question, listed)
        message = '%s\n\n%s' % (question, NSLocalizedString(
            "Their messages are hidden, not deleted, and can be restored from the "
            "Deleted group. Delete them permanently from there to remove them for good.", "Label"))
        try:
            shared = self._sharedContactKeys([c for b, c in pairs])
        except Exception as e:
            BlinkLogger().log_error('Cannot check which addresses are still in use: %s' % e)
            return
        spared = []
        if shared:
            choice = self._askAboutSharedMessages(title, message, shared)
            if choice is None:
                return
            if not choice:
                spared = list(shared)
        else:
            message = re.sub("%", "%%", message)
            ret = NSRunAlertPanel(title, message, NSLocalizedString("Delete", "Button title"), NSLocalizedString("Cancel", "Button title"), None)
            if ret != NSAlertDefaultReturn:
                return
        from SMSWindowManager import SMSWindowManager
        addressbook_manager = AddressbookManager()
        with addressbook_manager.transaction():
            SMSWindowManager().softDeleteContacts([c for b, c in pairs], spared=spared)
        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def restoreDeletedContacts(self, blink_contacts):
        pairs = self._addressbookContacts(blink_contacts)
        if not pairs:
            return
        from SMSWindowManager import SMSWindowManager
        addressbook_manager = AddressbookManager()
        with addressbook_manager.transaction():
            SMSWindowManager().restoreDeletedContacts([c for b, c in pairs])
        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def expungeContacts(self, blink_contacts):
        """Stage 2: delete for good, from inside the Deleted group.

        1. the contact leaves the Deleted group and is deleted from XCAP;
           that deletion purges the messages, downloaded files and public
           key of every address no other contact lists
           (purgeDataForDeletedContact),
        2. an address another contact still lists: the user is asked whether
           its messages stay (they are that contact's conversation too, and
           come back if stage 1 hid them) or are deleted as well,
        3. a conversation-remove for each purged address tells the other
           devices to drop the thread.
        """
        pairs = self._addressbookContacts(blink_contacts)
        if not pairs:
            return
        names = [b.name if len(b.name) else str(b.uri) for b, c in pairs]
        if len(pairs) == 1:
            question = NSLocalizedString("Permanently delete '%s'?", "Label") % names[0]
        else:
            question = NSLocalizedString("Permanently delete %d contacts?", "Label") % len(pairs)
            listed = '\n'.join(names[:10])
            if len(names) > 10:
                listed += '\n' + NSLocalizedString("and %d more", "Label") % (len(names) - 10)
            question = '%s\n\n%s' % (question, listed)
        message = '%s\n\n%s' % (question, NSLocalizedString(
            "The contact is removed from the server address book, and its messages and "
            "downloaded files are deleted on all your devices. This cannot be undone.", "Label"))
        title = NSLocalizedString("Delete Permanently", "Window title")
        try:
            shared = self._sharedContactKeys([c for b, c in pairs])
        except Exception as e:
            BlinkLogger().log_error('Cannot check which addresses are still in use: %s' % e)
            return
        # how many messages go, and how many more if those of the shared addresses go too
        counts = self._messageCountsForKeys(
            [key for c in (c for b, c in pairs) for key in self._contactKeys(c) if key not in shared],
            list(shared))
        if counts is not None:
            going_count, shared_count = counts
            if going_count == 1:
                line = NSLocalizedString("1 message is deleted.", "Label")
            else:
                line = NSLocalizedString("%d messages are deleted.", "Label") % going_count
            if shared_count:
                line += ' ' + NSLocalizedString("%d more belong to addresses other contacts list too.", "Label") % shared_count
            message = '%s\n\n%s' % (message, line)
        shared_messages = False
        if shared:
            choice = self._askAboutSharedMessages(title, message, shared, warning=True)
            if choice is None:
                return
            shared_messages = choice
        else:
            message = re.sub("%", "%%", message)
            ret = NSRunAlertPanel(title, message,
                                  NSLocalizedString("Delete", "Button title"),
                                  NSLocalizedString("Cancel", "Button title"), None)
            if ret != NSAlertDefaultReturn:
                return

        from SMSWindowManager import SMSWindowManager
        manager = SMSWindowManager()
        going = set(c.id for b, c in pairs)
        still_claimed = set()
        try:
            for other in AddressbookManager().get_contacts():
                if other.id in going:
                    continue
                for uri in other.uris:
                    key = self._canonical_contact_uri(uri.uri)
                    if key:
                        still_claimed.add(key)
        except Exception as e:
            BlinkLogger().log_error('Cannot check which addresses are still in use: %s' % e)
            return
        neighbours = manager._bonjourConversationKeys()

        purged = []
        kept = []
        shared = []     # another contact lists it too, erased because the user said so
        for b, contact in pairs:
            for key in manager._contactURIKeys(contact):
                if key in neighbours or key in purged or key in kept:
                    continue
                if key not in still_claimed:
                    purged.append(key)
                elif shared_messages:
                    shared.append(key)
                    purged.append(key)
                else:
                    kept.append(key)

        deleted_group = manager._conversationGroup(DELETED_GROUP_ID, create=False)
        addressbook_manager = AddressbookManager()
        with addressbook_manager.transaction():
            for b, contact in pairs:
                if deleted_group is not None and contact in set(deleted_group.contacts):
                    deleted_group.contacts.remove(contact)
            if deleted_group is not None:
                deleted_group.save()
            for b, contact in pairs:
                BlinkLogger().log_info('[trash] Contact %s deleted permanently' % (contact.name or contact.id))
                contact.delete()

        # Its stored picture goes with it; a failure is left to the
        # garbage collection of the next avatar sync.
        try:
            from AccountStorage import AccountStorage
            for b, contact in pairs:
                AccountStorage().remove_avatar(contact.id)
        except Exception as e:
            BlinkLogger().log_error('[avatar] Cannot delete the avatars of expunged contacts: %s' % e)

        for key in kept:
            BlinkLogger().log_info('[trash] Keeping the conversation with %s: another contact lists it' % key)
            manager.deleted_conversations.pop(key, None)
            try:
                manager.history.restore_conversation(None, key)
            except Exception as e:
                BlinkLogger().log_error('Cannot restore the conversation with %s: %s' % (key, e))
        if shared:
            BlinkLogger().log_info('[trash] Erasing the conversations with %s as asked, though another contact lists them' % ', '.join(shared))
            manager.purgeConversationsForURIs(shared, reason='contact deleted permanently, messages of shared addresses too')
        for key in purged:
            manager.deleted_conversations.pop(key, None)
        manager.announceConversationRemoval(purged)
        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def canMergeContacts(self, target, sources):
        if getattr(target, 'contact', None) is None or not isinstance(target.contact, Contact):
            return False
        return any(self._mergeableSource(target, source) for source in sources)

    @objc.python_method
    def _mergeableSource(self, target, source):
        if source is target:
            return False
        if isinstance(source, BlinkPresenceContact) and source.contact is not None:
            return source.contact.id != target.contact.id
        return isinstance(source, BonjourBlinkContact)

    @objc.python_method
    def mergeContacts(self, target, sources):
        """Fold several contacts into `target`, as dropping each on it does.

        Same steps as the drop in outlineView_acceptDrop_: the target gains
        every address it does not already have (a Bonjour row adds its
        instance id as a Bonjour address) and the first avatar if it has
        none; the source entries are then deleted from the address book.
        Their history stays -- every address is now the target's, so the
        purge on delete finds nothing orphaned.
        """
        if getattr(target, 'contact', None) is None or not isinstance(target.contact, Contact):
            return False
        sources = [s for s in sources if self._mergeableSource(target, s)]
        if not sources:
            return False

        names = [s.name for s in sources]
        listed = ', '.join(names[:10])
        if len(names) > 10:
            listed += ' ' + NSLocalizedString("and %d more", "Label") % (len(names) - 10)
        message = NSLocalizedString("Would you like to merge %s into %s", "Label") % (listed, target.name) + " (%s)?" % target.uri
        if not MergeContactController(message).runModal_(message):
            return False

        target_uris = {uri.uri for uri in target.contact.uris}
        target_changed = False
        for source in sources:
            if isinstance(source, BonjourBlinkContact) and source.contact is None:
                if source.id not in target_uris:
                    target.contact.uris.add(ContactURI(uri=source.id, type='Bonjour'))
                    target_uris.add(source.id)
                    target_changed = True
                continue
            for uri in source.contact.uris:
                if uri.uri not in target_uris:
                    target.contact.uris.add(ContactURI(uri=uri.uri, type=uri.type))
                    target_uris.add(uri.uri)
                    target_changed = True
            if target.avatar is DefaultUserAvatar() and source.avatar is not DefaultUserAvatar():
                avatar = PresenceContactAvatar(source.avatar.icon)
                avatar.path = avatar.path_for_contact(target.contact)
                avatar.save()
                target.avatar = avatar

        addressbook_manager = AddressbookManager()
        with addressbook_manager.transaction():
            if target_changed:
                target.contact.save()
            for source in sources:
                if isinstance(source, BlinkPresenceContact) and source.contact is not None:
                    BlinkLogger().log_info('Merged contact %s into %s' % (source.contact.id, target.contact.id))
                    source.contact.delete()
        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        return True

    @objc.python_method
    def deleteGroup(self, blink_group):
        message =  NSLocalizedString("Please confirm the deletion of group '%s' from the Contacts list. The contacts part of this group will be preserved. ", "Label") % blink_group.name
        message = re.sub("%", "%%", message)
        ret = NSRunAlertPanel(NSLocalizedString("Delete Group", "Window title"), message, NSLocalizedString("Delete", "Button title"), NSLocalizedString("Cancel", "Button title"), None)
        if ret == NSAlertDefaultReturn and blink_group in self.groupsList:
            if blink_group.deletable:
                blink_group.group.delete()
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

    @objc.python_method
    def deleteContactsFromGroup(self, blink_group):
        if blink_group not in self.groupsList:
            return
        self.deleteContacts(list(self.displayedContacts(blink_group)))

    @objc.python_method
    @run_in_gui_thread
    def handle_notification(self, notification):
        handler = getattr(self, '_NH_%s' % notification.name, Null)
        handler(notification)

    @objc.python_method
    def _NH_SIPApplicationWillStart(self, notification):
        # Load virtual groups
        vgm = VirtualGroupsManager()
        vgm.load()

        # Backup contacts before migration, just in case
        addressbook_manager = AddressbookManager()
        if hasattr(addressbook_manager, '_AddressbookManager__old_data'):
            old_data = addressbook_manager._AddressbookManager__old_data
            backup_contacts = []
            backup_groups = {}
            old_contacts = list(old_data['contacts'].values())
            old_groups = old_data['groups']
            for group_id in list(old_groups.keys()):
                if not old_groups[group_id].get('type'):
                    backup_group = {
                        'id'      : group_id,
                        'name'    : old_groups[group_id].get('name', ''),
                        'contacts': []
                    }
                    backup_groups[group_id] = backup_group
                else:
                    del old_groups[group_id]
            for item in old_contacts:
                for group_id, contacts in item.items():
                    for contact_id, contact_data in contacts.items():
                        backup_contact={
                            'id'              : unique_id(),
                            'name'            : contact_data.get('name', ''),
                            'default_uri'     : None,
                            'uris'            : [(contact_id, 'SIP')],
                            'preferred_media' : contact_data.get('prefered_media', 'messages'),
                            'icon'            : contact_data.get('icon', None),
                            'presence'        : {'policy': 'default', 'subscribe': False},
                            'dialog'          : {'policy': 'default', 'subscribe': False}
                        }
                        backup_contacts.append(backup_contact)
                        backup_groups[group_id]['contacts'].append(backup_contact['id'])
            if backup_contacts or backup_groups:
                backup_data = {"contacts": backup_contacts, "groups": list(backup_groups.values()), "version": 2}
                filename = "contacts_backup/%s.pickle" % (datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
                storage_path = ApplicationData.get(filename)
                makedirs(os.path.dirname(storage_path))
                try:
                    pickle.dump(backup_data, open(storage_path, "wb+"))
                except (IOError, pickle.PicklingError):
                    pass

    @objc.python_method
    def _NH_BlinkAccountGotMessageSummary(self, notification):
        if self.voicemail_group:
            self.voicemail_group.load_contacts()

    @objc.python_method
    def _NH_SIPAccountGotPresenceWinfo(self, notification):
        watcher_list = notification.data.watcher_list
        tmp_pending_watchers = dict((watcher.sipuri, watcher) for watcher in chain(watcher_list.pending, watcher_list.waiting))
        tmp_active_watchers  = dict((watcher.sipuri, 'active') for watcher in watcher_list.active)

        if notification.data.state == 'full':
            #BlinkLogger().log_info('Got %s information about subscribers to my availability for account %s' % (notification.data.state, notification.sender.id))
            # TODO: don't remove all of them, just the ones that match?
            self.pending_watchers_group.contacts = []
            self.pending_watchers_map[notification.sender.id] = tmp_pending_watchers
            self.active_watchers_map[notification.sender.id] = tmp_active_watchers
            all_pending_watchers = {}
            [all_pending_watchers.update(d) for d in list(self.pending_watchers_map.values())]
            for watcher in all_pending_watchers.values():
                uri = sip_prefix_pattern.sub('', watcher.sipuri)
                try:
                    gui_watcher = next(contact for contact in self.pending_watchers_group.contacts if contact.uri == uri)
                except StopIteration:
                    if uri == notification.sender.id:
                        continue

                    if not self.presencePolicyExistsForURI_(watcher.sipuri):
                        BlinkLogger().log_debug("New subscription to my availability for %s requested by %s" % (notification.sender.id, uri))
                        gui_watcher = BlinkPendingWatcher(watcher)
                        self.pending_watchers_group.contacts.append(gui_watcher)

                        if not ContactListModel.pending_watcher_notification_shown:
                            ContactListModel.pending_watcher_notification_shown = True

                            nc_title = NSLocalizedString("New Contact Request", "System notification title")
                            nc_subtitle = NSLocalizedString("From %s", "System notification subtitle") % gui_watcher.name
                            nc_body = NSLocalizedString("This contact wishes to see your availability", "System notification body")
                            NSApp.delegate().gui_notify(nc_title, nc_body, nc_subtitle)
                    else:
                        BlinkLogger().log_debug("Account %s already has a policy for my availability for %s" % (notification.sender.id, uri))

            for watcher in tmp_active_watchers.keys():
                uri = sip_prefix_pattern.sub('', watcher)
                BlinkLogger().log_debug("%s is subscribed to my availability for %s" % (uri, notification.sender.id))

        elif notification.data.state == 'partial':
            #BlinkLogger().log_info('Got %s information about subscribers to my availability for account %s' % (notification.data.state, notification.sender.id))
            for watcher in tmp_pending_watchers.values():
                uri = sip_prefix_pattern.sub('', watcher.sipuri)
                try:
                    gui_watcher = next(contact for contact in self.pending_watchers_group.contacts if contact.uri == uri)
                except StopIteration:
                    if uri == notification.sender.id:
                        continue

                    if not self.presencePolicyExistsForURI_(watcher.sipuri):
                        BlinkLogger().log_debug("New subscription to my availability for %s requested by %s" % (notification.sender.id, uri))
                        gui_watcher = BlinkPendingWatcher(watcher)
                        self.pending_watchers_group.contacts.append(gui_watcher)

                        if not ContactListModel.pending_watcher_notification_shown:
                            ContactListModel.pending_watcher_notification_shown = True

                            nc_title = NSLocalizedString("New Contact Request", "System notification title")
                            nc_subtitle = NSLocalizedString("From %s", "System notification subtitle") % gui_watcher.name
                            nc_body = NSLocalizedString("This contact wishes to see your availability", "System notification body")
                            NSApp.delegate().gui_notify(nc_title, nc_body, nc_subtitle)
                    else:
                        BlinkLogger().log_debug("Account %s already has a policy for my availability for %s" % (notification.sender.id, uri))

                else:
                    # TODO: set displayname if it didn't have one?
                    pass

            terminated_watchers = set([watcher.sipuri for watcher in watcher_list.terminated])
            for sipuri in terminated_watchers:
                uri = sip_prefix_pattern.sub('', sipuri)
                BlinkLogger().log_info("Subscription to my availability for %s from %s is terminated" % (notification.sender.id, uri))
                try:
                    gui_watcher = next(contact for contact in self.pending_watchers_group.contacts if contact.uri == uri)
                except StopIteration:
                    pass
                else:
                    self.pending_watchers_group.contacts.remove(gui_watcher)
                    del self.pending_watchers_map[notification.sender.id][watcher.sipuri]
                    try:
                        del self.active_watchers_map[notification.sender.id][watcher.sipuri]
                    except KeyError:
                        pass


        self.renderPendingWatchersGroupIfNecessary()

    @objc.python_method
    def _NH_SIPApplicationDidStart(self, notification):
        # Deferred: at this point the accounts may not be loaded and the
        # addressbook certainly is not, so asking now reports an empty world.
        call_later(5, self.logContactsForOwnAccounts)

        # Calls group: log the groups and give them their `kind`, once, a
        # little later than the contacts log -- the addressbook is populated
        # from XCAP after startup, and stamping before it arrives would find
        # nothing to stamp. Idempotent, so a later sync changes nothing.
        call_later(20, calls_group_startup_check)

        # Load virtual groups
        self.all_contacts_group.load_group()
        self.no_group.load_group()
        self.pending_watchers_group.load_group()
        self.blocked_contacts_group.load_group()
        self.online_contacts_group.load_group()
        self.addressbook_group.load_group()
        self.voicemail_group.load_group()

        settings = SIPSimpleSettings()

        self.missed_calls_group.setInitialPeriod(settings.contacts.missed_calls_period)
        self.missed_calls_group.load_group()

        self.incoming_calls_group.setInitialPeriod(settings.contacts.incoming_calls_period)
        self.incoming_calls_group.load_group()

        self.outgoing_calls_group.setInitialPeriod(settings.contacts.outgoing_calls_period)
        self.outgoing_calls_group.load_group()

        # Test contacts: not on the first run any more, but once an account's
        # addressbook has been fetched (fileTestNumbers, after the settle) --
        # created before it, they duplicated what the server already had.
        # Accounts without XCAP have nothing to wait for.
        call_later(25, self.fileTestNumbers)

        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.contact_backup_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(3600.0, self, "checkContactBackup:", None, True)
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(30.0, self, "checkContactBackup:", None, False)

    @objc.python_method
    def _NH_SIPApplicationWillEnd(self, notification):
        if self.contact_backup_timer is not None and self.contact_backup_timer.isValid():
            self.contact_backup_timer.invalidate()
        self.contact_backup_timer = None

    @objc.python_method
    def _NH_XCAPManagerDidReloadData(self, notification):
        """Create nothing here -- only after the reload has settled.

        This notification is handled by AddressbookManager too, and the order
        of observers is arbitrary. Its handler ends by deleting every local
        contact and group the document it just fetched does not contain
        (sipsimple addressbook.py:1330-1335). Anything created from inside
        this notification is therefore liable to be deleted moments later by
        the very same event -- which is what happened on the first run: three
        contacts created here were deleted by the reload, leaving objects that
        still owned their ids, and the next reload (by then the server DID
        have them) raised DuplicateIDError six times.

        So the work is deferred. By the time it runs, sipsimple's handler has
        finished, the transaction has been pushed, and a contact created is an
        ordinary local write that goes to the server and comes back -- the same
        path a contact added by hand takes.
        """
        try:
            account = notification.sender.account
        except AttributeError:
            account = None
        call_later(XCAP_SETTLE_DELAY, self._callsGroupAfterReload, account)

    @objc.python_method
    def _callsGroupAfterReload(self, account):
        # Everything below is this device reconciling itself with the document
        # the server just handed it -- repair_contact_addresses rewriting a
        # stale spelling, the kind-groups being filed, calls being backfilled.
        # None of it is news to the other devices: they run the same pass
        # against the same document. Announcing it (application/sylk-addressbook-update)
        # made every launch tell every device the addressbook had changed.
        try:
            from SMSWindowManager import SMSWindowManager
            _sms = SMSWindowManager()
        except Exception:
            _sms = None
        if _sms is not None:
            _sms.suppressAddressbookNotifications()
        _started = time.time()
        BlinkLogger().log_info('[ab] [lifecycle] Addressbook: post-reload pass starting %ds after the '
                               'document was applied (the repairs inside it are once per run)'
                               % XCAP_SETTLE_DELAY)
        try:
            calls_group_startup_check(xcap_loaded=True)
            if account is not None:
                backfill_call_contacts(account)
        finally:
            if _sms is not None:
                _sms.resumeAddressbookNotifications()
            BlinkLogger().log_info('[ab] [lifecycle] Addressbook: post-reload pass finished in %.1fs -- '
                                   'from here a contact change is a user edit and IS announced'
                                   % (time.time() - _started))

        # Merge duplicate contacts only now: the document the server handed us
        # has been applied, so the merge decides on what every other device
        # sees rather than on the cache. And after notifications resumed on
        # purpose: a merge deletes contacts, and the other devices must hear
        # of it, or they keep the copies this device dropped.
        try:
            if _sms is not None:
                _sms.mergeMessagesGroupDuplicates()
        except Exception as e:
            BlinkLogger().log_info('Duplicate contact merge failed: %s' % e)

        # The addressbook of this account reflects the server now: what waits
        # for that (the server call history, the test contacts) can go ahead.
        if account is not None:
            import HistoryManager
            first = account.id not in HistoryManager.addressbook_settled
            HistoryManager.addressbook_settled.add(account.id)
            if first:
                BlinkLogger().log_info('[ab] [lifecycle] Addressbook of %s settled' % account.id)
            self.nc.post_notification('BlinkAddressbookDidSettle', sender=account)
            self.fileTestNumbers()

    @objc.python_method
    def _NH_AudioCallLoggedToHistory(self, notification):
        if not NSApp.delegate().history_enabled:
            return

        # Calls group: file the other party. Every audio call, live or replayed
        # from the server history, arrives here -- which is why this is the one
        # hook rather than the nine write sites.
        try:
            account = None
            local_party = getattr(notification.data, 'local_party', None)
            if local_party and local_party != 'bonjour@local':
                try:
                    account = AccountManager().get_account(local_party)
                except KeyError:
                    account = None
            # Not while quitting: calls ended by the shutdown arrive here
            # after the contact list has been torn down, the lookup finds
            # nothing and a duplicate contact was created on every quit
            # during a call. The next call files the party instead.
            if getattr(NSApp.delegate(), 'terminating', False):
                BlinkLogger().log_info('[cdr] not filing %s: the application is quitting' % notification.data.remote_party)
            elif local_party == 'bonjour@local':
                # The Bonjour account has no XCAP addressbook: its calls stay in the
                # local history, keyed by the neighbour. Filed, the party's LAN
                # address (user@192.168.x.x) went to the addressbook every device shares.
                BlinkLogger().log_info('[cdr] not filing %s: a Bonjour call is not written to the addressbook' % notification.data.remote_party)
            else:
                ensure_call_contact(notification.data.remote_party, account)
        except Exception as e:
            BlinkLogger().log_error('[cdr] cannot file the caller: %s' % e)

        # And note when they were last on a call, so the group reorders as
        # calls happen rather than only at the next restart. In-memory only.
        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
            manager.noteCallTime(notification.data.remote_party,
                                 datetime.datetime.utcnow())
            # Not BlinkContactsHaveChanged: that redraws, it does not reorder.
            # This is the same signal a new message sends, and the handler now
            # re-sorts the Calls group as well as Messages.
            manager._postConversationOrderChanged(None)
        except Exception as e:
            BlinkLogger().log_error('[cdr] cannot note the call time: %s' % e)

        settings = SIPSimpleSettings()
        if notification.data.direction == 'incoming':
            if notification.data.missed:
                if settings.contacts.enable_missed_calls_group:
                    self.missed_calls_group.load_contacts(force_reload=True)
            else:
                if settings.contacts.enable_incoming_calls_group:
                    self.incoming_calls_group.load_contacts(force_reload=True)
        else:
            if settings.contacts.enable_outgoing_calls_group:
                self.outgoing_calls_group.load_contacts(force_reload=True)

    @objc.python_method
    def _NH_CFGSettingsObjectDidChange(self, notification):
        settings = SIPSimpleSettings()
        if "contacts.enable_address_book" in notification.data.modified:
            if settings.contacts.enable_address_book and self.addressbook_group not in self.groupsList:
                self.addressbook_group.loadAddressBook()
                position = len(self.groupsList) if self.groupsList else 0
                self.groupsList.insert(position, self.addressbook_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
            elif not settings.contacts.enable_address_book and self.addressbook_group in self.groupsList:
                self.groupsList.remove(self.addressbook_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        if "contacts.enable_incoming_calls_group" in notification.data.modified:
            if settings.contacts.enable_incoming_calls_group and self.incoming_calls_group not in self.groupsList:
                self.incoming_calls_group.load_contacts()
                position = len(self.groupsList) if self.groupsList else 0
                self.groupsList.insert(position, self.incoming_calls_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
            elif not settings.contacts.enable_incoming_calls_group and self.incoming_calls_group in self.groupsList:
                self.groupsList.remove(self.incoming_calls_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        if "contacts.enable_voicemail_group" in notification.data.modified:
            if settings.contacts.enable_voicemail_group and self.voicemail_group not in self.groupsList:
                self.voicemail_group.load_contacts()
                position = len(self.groupsList) if self.groupsList else 0
                self.groupsList.insert(position, self.voicemail_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
            elif not settings.contacts.enable_voicemail_group and self.voicemail_group in self.groupsList:
                self.groupsList.remove(self.voicemail_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        if "contacts.enable_outgoing_calls_group" in notification.data.modified:
            if settings.contacts.enable_outgoing_calls_group and self.outgoing_calls_group not in self.groupsList:
                self.outgoing_calls_group.load_contacts()
                position = len(self.groupsList) if self.groupsList else 0
                self.groupsList.insert(position, self.outgoing_calls_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
            elif not settings.contacts.enable_outgoing_calls_group and self.outgoing_calls_group in self.groupsList:
                self.groupsList.remove(self.outgoing_calls_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        if "contacts.enable_missed_calls_group" in notification.data.modified:
            if settings.contacts.enable_missed_calls_group and self.missed_calls_group not in self.groupsList:
                self.missed_calls_group.load_contacts()
                position = len(self.groupsList) if self.groupsList else 0
                self.groupsList.insert(position, self.missed_calls_group)
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
                self.saveGroupPosition()
            elif not settings.contacts.enable_missed_calls_group and self.missed_calls_group in self.groupsList:
                self.groupsList.remove(self.missed_calls_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        if "contacts.enable_online_group" in notification.data.modified:
            if settings.contacts.enable_online_group and self.online_contacts_group not in self.groupsList:
                position = len(self.groupsList) if self.groupsList else 0
                self.groupsList.insert(position, self.online_contacts_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
            elif not settings.contacts.enable_online_group and self.online_contacts_group in self.groupsList:
                self.groupsList.remove(self.online_contacts_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        if "contacts.enable_no_group" in notification.data.modified:
            if settings.contacts.enable_no_group and self.no_group not in self.groupsList:
                position = len(self.groupsList) if self.groupsList else 0
                self.groupsList.insert(position, self.no_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
            elif not settings.contacts.enable_no_group and self.no_group in self.groupsList:
                self.groupsList.remove(self.no_group)
                self.saveGroupPosition()
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        if isinstance(notification.sender, Account):
            account = notification.sender
            if set(['enabled', 'presence.enabled']).intersection(notification.data.modified) and not account.enabled or not account.presence.enabled:
                self.pending_watchers_map.pop(account.id, None)

            if set(['enabled', 'message_summary.voicemail_uri', 'message_summary.enabled']).intersection(notification.data.modified):
                self.voicemail_group.load_contacts()

    @objc.python_method
    def _NH_SIPAccountDidActivate(self, notification):
        if notification.sender is BonjourAccount():
            self.bonjour_group.load_group()
            # Before discovery has said anything, so a conversation the user
            # had yesterday is in the list from the moment the group appears
            # rather than only if its neighbour happens to be around.
            self.bonjour_group.load_offline_contacts()
            positions = [g.position for g in AddressbookManager().get_groups()+VirtualGroupsManager().get_groups() if g.position is not None]
            positions.sort()
            self.groupsList.insert(bisect.bisect_left(positions, self.bonjour_group.group.position or 0), self.bonjour_group)
            self.positionBonjourGroup()
            self.nc.post_notification("BonjourGroupWasActivated", sender=self)
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        else:
            try:
                del self.active_watchers_map[notification.sender.id]
            except KeyError:
                pass

        self.voicemail_group.load_contacts()

    @objc.python_method
    def _NH_SIPAccountDidDeactivate(self, notification):
        if notification.sender is BonjourAccount():
            for blink_contact in  self.bonjour_group.not_filtered_contacts:
                self.bonjour_group.not_filtered_contacts.remove(blink_contact)
                blink_contact.destroy()

            for blink_contact in self.bonjour_group.contacts:
                self.bonjour_group.contacts.remove(blink_contact)
                blink_contact.destroy()

            try:
                self.groupsList.remove(self.bonjour_group)
            except ValueError:
                pass
            else:
                self.nc.post_notification("BonjourGroupWasDeactivated", sender=self)
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)

        self.voicemail_group.load_contacts()

    @objc.python_method
    def _NH_BonjourAccountDidAddNeighbour(self, notification):
        # BlinkLogger().log_info('startup: BonjourAccountDidAddNeighbour enter')
        neighbour = notification.data.neighbour
        record = notification.data.record
        display_name = record.name
        host = record.host
        uri = record.uri
        id = record.id
        settings = SIPSimpleSettings()
        BlinkLogger().log_debug("Add Bonjour neighbour %s: %s" % (id, uri))

        # Not ourselves. This machine advertises itself on the same network
        # it listens on, so its own record comes back through discovery like
        # anybody else's -- the id is settings.instance_id and the URI is
        # character for character the one we just published:
        #
        #   TLS Bonjour neighbour 3f3c29ca-… added: Adrian Georgescu (AG14Pro)
        #       <sip:52398167@192.168.3.66:62314;transport=tls>
        #   Published Bonjour TLS neighbour Adrian Georgescu
        #       <sip:52398167@192.168.3.66:62314;transport=tls>
        #
        # A row for it is a conversation with this application, on a
        # transport that would have to talk to its own listening socket.
        if is_own_bonjour_id(id):
            BlinkLogger().log_debug('Ignoring our own Bonjour advertisement %s <%s>'
                                    % (id, uri))
            return

        # Remembered before the transport filter, not after: a neighbour
        # announced only over a transport this machine does not use is still
        # that machine, and their name is still the answer for the row their
        # messages will draw.
        remember_bonjour_neighbour(id, display_name or 'Unknown', host)

        nickname = bonjour_nickname(id)
        display_name = nickname or ('%s (%s)' % ((display_name or 'Unknown'), host))

        if uri.transport not in settings.sip.transport_list:
            return

        note = record.presence.note if record.presence is not None else None
        if not note and record.presence is not None and record.presence.state is not None:
            note = record.presence.state.title()

        if neighbour not in (blink_contact.bonjour_neighbour for blink_contact in self.bonjour_group.not_filtered_contacts):
            blink_contact = BonjourBlinkContact(uri, neighbour, id, name=display_name)
            blink_contact.presence_state = record.presence.state.lower() if record.presence is not None and record.presence.state is not None else None
            blink_contact.detail = note if note else sip_prefix_pattern.sub('', blink_contact.uri)
            self.bonjour_group.not_filtered_contacts.append(blink_contact)

        try:
            blink_contact = next((blink_contact for blink_contact in self.bonjour_group.contacts if blink_contact.id == id))
        except StopIteration:
            blink_contact = BonjourBlinkContact(uri, neighbour, id, name=display_name)
            BlinkLogger().log_info("%s Bonjour neighbour %s added: %s <%s>" % (uri.transport.upper(), id, display_name, uri))
            blink_contact.presence_state = record.presence.state.lower() if record.presence is not None and record.presence.state is not None else None
            blink_contact.detail = note if note else sip_prefix_pattern.sub('', blink_contact.uri)
            self.bonjour_group.contacts.append(blink_contact)
            self.bonjour_group.sortContacts()
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self.bonjour_group)

        else:
            if blink_contact.bonjour_neighbour is None:
                # An entry restored from history, being met for the first
                # time this session. Its aor is a placeholder that no
                # transport comparison can reason about, so take the real
                # one outright rather than through the promotion test below.
                blink_contact.update_uri(uri)
                BlinkLogger().log_info("Bonjour neighbour %s is back: %s <%s>" % (id, display_name, uri))
            elif bonjour_transport_rank(uri.transport) > bonjour_transport_rank(blink_contact.aor.transport):
                # A better answer for the same machine than the one this row
                # is holding. Was a fixed udp < tcp < tls ladder, which is
                # why TLS was always what a Bonjour conversation ended up
                # routed over whatever the account said.
                blink_contact.update_uri(uri)

            blink_contact.name = display_name
            blink_contact.bonjour_neighbour = neighbour
            blink_contact.presence_state = record.presence.state.lower() if record.presence is not None and record.presence.state is not None else None
            blink_contact.detail = note if note else sip_prefix_pattern.sub('', blink_contact.uri)
            BlinkLogger().log_info("%s Bonjour neighbour %s updated: %s <%s>" % (uri.transport.upper(), id, display_name, blink_contact.uri))

        self.bonjour_group.sortContacts()
        self.nc.post_notification("BlinkContactsHaveChanged", sender=self.bonjour_group)
        # BlinkLogger().log_info('startup: BonjourAccountDidAddNeighbour exit')

    @objc.python_method
    def _NH_BonjourAccountDidUpdateNeighbour(self, notification):
        # BlinkLogger().log_info('startup: BonjourAccountDidUpdateNeighbour enter')
        neighbour = notification.data.neighbour
        record = notification.data.record
        display_name = record.name
        host = record.host
        uri = record.uri
        id = record.id
        settings = SIPSimpleSettings()

        if uri.transport not in settings.sip.transport_list:
            # BlinkLogger().log_info('startup: BonjourAccountDidUpdateNeighbour exit (transport filtered)')
            return

        remember_bonjour_neighbour(id, record.name or 'Unknown', host)
        nickname = bonjour_nickname(id)
        display_name = nickname or ('%s (%s)' % ((display_name or 'Unknown'), host))

        BlinkLogger().log_debug("Update Bonjour neighbour %s: %s" % (id, uri))

        note = record.presence.note if record.presence is not None else None
        if not note and record.presence is not None and record.presence.state is not None:
            note = record.presence.state.title()

        try:
            blink_contact = next((blink_contact for blink_contact in self.bonjour_group.contacts if blink_contact.bonjour_neighbour==neighbour))
        except StopIteration:
            # BlinkLogger().log_info('startup: BonjourAccountDidUpdateNeighbour exit (no match)')
            return
        else:
            blink_contact.name = display_name
            blink_contact.update_uri(uri)
            blink_contact.presence_state = record.presence.state.lower() if record.presence is not None and record.presence.state is not None else None
            blink_contact.detail = note if note else sip_prefix_pattern.sub('', blink_contact.uri)
            self.bonjour_group.sortContacts()
            BlinkLogger().log_info("%s Bonjour neighbour %s updated: %s <%s>" % (uri.transport.upper(), id, display_name, blink_contact.uri))
            self.nc.post_notification("BlinkContactsHaveChanged", sender=blink_contact)
        # BlinkLogger().log_info('startup: BonjourAccountDidUpdateNeighbour exit')

    @objc.python_method
    def _NH_BonjourAccountDidRemoveNeighbour(self, notification):
        # BlinkLogger().log_info('startup: BonjourAccountDidRemoveNeighbour enter')
        record = notification.data.record
        display_name = record.name
        uri = record.uri
        id = record.id

        # Bound before the lookup that may not find one: this used to be
        # destroyed inside the second else below, where the name is unbound
        # if the first lookup raised -- a NameError waiting for a neighbour
        # that was in one list and not the other.
        all_blink_contact = None
        try:
            all_blink_contact = next((blink_contact for blink_contact in self.bonjour_group.not_filtered_contacts if blink_contact.bonjour_neighbour==notification.data.neighbour))
        except StopIteration:
            pass
        else:
            self.bonjour_group.not_filtered_contacts.remove(all_blink_contact)

        try:
            blink_contact = next((blink_contact for blink_contact in list(self.bonjour_group.contacts) if blink_contact.bonjour_neighbour==notification.data.neighbour))
        except StopIteration:
            pass
        else:
            BlinkLogger().log_debug("Bonjour neighbour %s removed: %s <%s>" % (id, display_name, uri))
            self.bonjour_group.contacts.remove(blink_contact)
            # Whether the neighbour is still reachable another way. The same
            # machine announces itself over several transports and each one
            # is its own record, so losing the TLS announcement does not mean
            # losing the neighbour -- and a row that has a replacement must
            # not also be kept as an offline one, or the same person appears
            # twice, once live and once not.
            # The best announcement still standing for the same machine.
            # Three hand-written transport cases before, one per transport
            # the row might have been holding, which between them did not
            # cover every combination and could not follow a configured
            # preference at all -- now it is the same ranking the promotion
            # above uses, asked of whatever is left.
            remaining = [n for n in self.bonjour_group.not_filtered_contacts
                         if n is not blink_contact
                         and n.aor.user == blink_contact.aor.user
                         and n.aor.host == blink_contact.aor.host]
            replaced = False
            if remaining:
                best = max(remaining, key=lambda n: bonjour_transport_rank(n.aor.transport))
                self.bonjour_group.contacts.append(best)
                replaced = True
                BlinkLogger().log_debug('Bonjour neighbour %s kept over %s'
                                        % (id, best.aor.transport))

            if not replaced and self.bonjour_group.has_conversation(blink_contact.id):
                # Kept, not destroyed. Everything they ever said is still in
                # the table under this instance id, and destroying the row
                # was the only reason it could not be read: nothing else in
                # the application can reach a Bonjour conversation without
                # one. The row goes grey and stays put; if they come back,
                # the add handler adopts this same object and it goes green
                # again rather than a second one appearing beside it.
                blink_contact.bonjour_neighbour = None
                blink_contact.presence_state = None
                blink_contact.name = bonjour_display_name(blink_contact.id, blink_contact.name)
                blink_contact.update_uri(bonjour_offline_uri(blink_contact.id))
                blink_contact.detail = bonjour_offline_detail()
                self.bonjour_group.contacts.append(blink_contact)
                BlinkLogger().log_info("Bonjour neighbour %s left; its conversation is kept" % id)
            else:
                blink_contact.destroy()

            if all_blink_contact is not None:
                all_blink_contact.destroy()
            self.bonjour_group.sortContacts()
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self.bonjour_group)
        # BlinkLogger().log_info('startup: BonjourAccountDidRemoveNeighbour exit')

    @objc.python_method
    def _NH_BlinkOnlineContactMustBeRemoved(self, notification):
        blink_contact = notification.sender
        try:
            self.online_contacts_group.contacts.remove(blink_contact)
        except IndexError:
            pass
        else:
            blink_contact.destroy()
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self.online_contacts_group)

    @objc.python_method
    def _NH_AddressbookPolicyWasActivated(self, notification):
        policy = notification.sender

        if policy.presence.policy == 'block':
            # A presence block is the Blocked group's business: with no contact
            # behind it, it becomes a blocked contact. Before the addressbook has
            # loaded, the startup pass (sync_blocked_with_policies) does this.
            if blocked_sync_done():
                sync_blocked_policy(policy)

            # remove from pending group
            try:
                gui_watcher = next(contact for contact in self.pending_watchers_group.contacts if contact.uri == policy.uri)
            except StopIteration:
                pass
            else:
                self.pending_watchers_group.contacts.remove(gui_watcher)
                self.renderPendingWatchersGroupIfNecessary()

    @objc.python_method
    def _NH_AddressbookPolicyWasDeleted(self, notification):
        policy = notification.sender
        if policy.presence.policy == 'block':
            changes = 0
            # remove from blocked
            try:
                policy_contact = next(contact for contact in self.blocked_contacts_group.contacts if contact.policy == policy)
            except StopIteration:
                pass
            else:
                self.blocked_contacts_group.contacts.remove(policy_contact)
                self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
                changes += 1

            # add to pending if we have watchers
            for watcher_dict in self.pending_watchers_map.values():
                for watcher in list(watcher_dict.values()):
                    if not self.presencePolicyExistsForURI_(watcher.sipuri):
                        uri = sip_prefix_pattern.sub('', watcher.sipuri)
                        try:
                            gui_watcher = next(contact for contact in self.pending_watchers_group.contacts if contact.uri == uri)
                        except StopIteration:
                            gui_watcher = BlinkPendingWatcher(watcher)
                            self.pending_watchers_group.contacts.append(gui_watcher)
                            self.pending_watchers_group.sortContacts()
                            changes += 1

            if changes:
                self.renderPendingWatchersGroupIfNecessary()

    @objc.python_method
    def isBlockedAddressbookGroup(self, group):
        """Whether a raw addressbook Group is the Blocked one.

        Same kind-then-name rule the rest of this work uses, so a renamed
        Blocked group is still recognised.
        """
        try:
            if str(getattr(group, 'kind', '') or '').strip().lower() == BLOCKED_GROUP_KIND:
                return True
            return str(getattr(group, 'name', '') or '').strip().lower() == BLOCKED_GROUP_NAME.lower()
        except Exception:
            return False

    @objc.python_method
    def setContactBlockedInAllContacts(self, contact, blocked):
        """Keep a blocked contact out of All Contacts, and put it back after.

        All Contacts and Blocked are mutually exclusive in the UI: somebody you
        have blocked should not still be sitting in the list of everybody you
        know. This is presentation only -- the contact is untouched, and
        unblocking restores the row.
        """
        try:
            existing = next((blink_contact for blink_contact in self.all_contacts_group.contacts
                             if blink_contact.contact == contact), None)
            if blocked:
                if existing is None:
                    return
                self.all_contacts_group.contacts.remove(existing)
                existing.destroy()
            else:
                if existing is not None:
                    return
                self.all_contacts_group.contacts.append(
                    AllContactsBlinkGroupBlinkPresenceContact(contact, log_presence_transitions=True))
            self.all_contacts_group.sortContacts()
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self.all_contacts_group)
        except Exception as e:
            BlinkLogger().log_error('Cannot update All Contacts for a blocked contact: %s' % e)

    @objc.python_method
    def _NH_AddressbookContactWasActivated(self, notification):
        contact = notification.sender

        blink_contact = BlinkPresenceContact(contact, log_presence_transitions = True)
        all_blink_contact = AllContactsBlinkGroupBlinkPresenceContact(contact, log_presence_transitions = True)

        # All Contacts and Blocked are mutually exclusive in the UI.
        blocked = False
        try:
            blocked = is_blocked_party(contact.uris[0].uri) if len(contact.uris) else False
        except Exception:
            blocked = False

        if not blocked:
            self.all_contacts_group.contacts.append(all_blink_contact)
            self.all_contacts_group.sortContacts()
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self.all_contacts_group)
        if not self.getBlinkGroupsForBlinkContact(blink_contact):
            blink_contact = BlinkPresenceContact(contact)
            self.no_group.contacts.append(blink_contact)
            self.no_group.sortContacts()
            self.nc.post_notification("BlinkContactsHaveChanged", sender=self.no_group)

        if contact.presence.policy != 'default':
            for address in contact.uris:
                try:
                    gui_watcher = next(contact for contact in self.pending_watchers_group.contacts if contact.uri == address.uri)
                except StopIteration:
                    pass
                else:
                    self.pending_watchers_group.contacts.remove(gui_watcher)
                    self.renderPendingWatchersGroupIfNecessary()

    @objc.python_method
    def _NH_AddressbookContactWasDeleted(self, notification):
        contact = notification.sender
        uris = []
        try:
            uris = [str(uri.uri) for uri in contact.uris]
        except Exception:
            uris = []
        blink_contact = next(blink_contact for blink_contact in self.all_contacts_group.contacts if blink_contact.contact == contact)
        blink_contact.avatar.delete()
        self.removeContactFromBlinkGroups(contact, [self.all_contacts_group, self.no_group, self.online_contacts_group, self.unread_group])
        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.addPendingWatchers()
        NSApp.delegate().contactsWindowController.tellMeWhenContactBecomesAvailableList.discard(contact)
        # A contact removed by another device (or by another client's merge
        # picking a different survivor) arrives here through a fetched
        # document. The messages, files and key under its addresses are this
        # device's data, not the address book's: removing an entry elsewhere
        # must not erase them here. Only a delete made on this device purges.
        # An older sipsimple posts no data: treat it as local, as before.
        if getattr(notification.data, 'remote', False):
            BlinkLogger().log_info('Keeping the history of %s: the contact %s was removed '
                                   'on another device' % (', '.join(uris) or '-', contact.id))
            return
        self.purgeDataForDeletedContact(contact, uris)

    @objc.python_method
    def purgeDataForDeletedContact(self, contact, uris):
        """Delete the stored data of addresses the contact took with it.

        An address that another contact still lists keeps everything: the
        messages, files and key under it belong to that contact just as
        much as to the one that was deleted, and deleting a duplicate
        entry must not take a live conversation with it. Only an address
        that nobody claims any more is purged.
        """
        if not uris:
            return

        deleted = []
        for uri in uris:
            key = self._canonical_contact_uri(uri)
            if key and key not in deleted:
                deleted.append(key)
        if not deleted:
            return

        still_claimed = set()
        try:
            for other in AddressbookManager().get_contacts():
                if other.id == contact.id:
                    continue
                for uri in other.uris:
                    key = self._canonical_contact_uri(uri.uri)
                    if key:
                        still_claimed.add(key)
        except Exception as e:
            # Without a trustworthy picture of who owns what, deleting is
            # the one thing that cannot be taken back. Keep the data.
            BlinkLogger().log_error('Cannot check which addresses are still in use, '
                                    'keeping the data of the deleted contact: %s' % e)
            return

        orphaned = [uri for uri in deleted if uri not in still_claimed]
        kept = [uri for uri in deleted if uri in still_claimed]
        if kept:
            BlinkLogger().log_info('Keeping the history of %s: still listed by another contact'
                                   % ', '.join(kept))
        if not orphaned:
            return

        try:
            from SMSWindowManager import SMSWindowManager
            manager = SMSWindowManager()
            # Never a neighbour's conversation. A Bonjour conversation is
            # keyed by an instance id and is not address book state at all;
            # if such a key has found its way onto a contact -- as one did,
            # created by the unread-restore path at launch -- then deleting
            # that contact would take the neighbour's whole history and
            # their downloaded files with it, which is not what deleting a
            # contact means. The Bonjour group's own Delete Conversation is
            # the way to remove one, and it says so first.
            neighbours = manager._bonjourConversationKeys()
            spared = [uri for uri in orphaned
                      if manager._canonical_uri(uri) in neighbours]
            if spared:
                BlinkLogger().log_info('Keeping the Bonjour conversation(s) of %s: '
                                       'a neighbour is not address book state'
                                       % ', '.join(spared))
                orphaned = [uri for uri in orphaned
                            if manager._canonical_uri(uri) not in neighbours]
            if orphaned:
                manager.purgeConversationsForURIs(orphaned)
        except Exception as e:
            BlinkLogger().log_error('Cannot purge the data of a deleted contact: %s' % e)

    @objc.python_method
    def _NH_BlinkContactAvatarDidChange(self, notification):
        ids = getattr(notification.data, 'ids', None) or set()
        if not ids:
            return
        changed = []
        for blink_group in self.allGroupsList:
            for blink_contact in blink_group.contacts:
                if not isinstance(blink_contact, BlinkPresenceContact):
                    continue
                contact = blink_contact.contact
                if contact is None or contact.id not in ids:
                    continue
                blink_contact.avatar = PresenceContactAvatar.from_contact(contact)
                changed.append(blink_contact)
        for blink_contact in changed:
            self.nc.post_notification("BlinkContactsHaveChanged", sender=blink_contact)

    @objc.python_method
    def _NH_AddressbookContactDidChange(self, notification):
        contact = notification.sender

        uri_attributes = set(['uris.default', 'uris', 'name'])
        icon_attributes = set(['icon_info.url', 'icon_info.etag', 'icon_info.local',
                               'avatar_pending'])

        if set(uri_attributes | icon_attributes).intersection(notification.data.modified):
            groups = [blink_group for blink_group in self.allGroupsList if any(isinstance(item, BlinkPresenceContact) and item.contact == contact for item in blink_group.contacts)]
            for blink_contact in (blink_contact for blink_contact in chain(*(g.contacts for g in groups)) if blink_contact.contact == contact):
                if uri_attributes.intersection(notification.data.modified):
                    blink_contact.detail = blink_contact.uri
                    blink_contact._set_username_and_domain()

                    for uri in list(blink_contact.pidfs_map.copy().keys()):
                        if blink_contact is None:
                            continue
                        has_uri = any(u for u in blink_contact.uris if u.uri == uri)
                        if not has_uri:
                            try:
                                del blink_contact.pidfs_map[uri]
                            except KeyError:
                                pass
                            else:
                                blink_contact.handle_pidfs()

                if icon_attributes.intersection(notification.data.modified):
                    blink_contact.avatar = PresenceContactAvatar.from_contact(contact)
                self.nc.post_notification("BlinkContactsHaveChanged", sender=blink_contact)

            [g.sortContacts() for g in groups]

        if not contact.presence.subscribe:
            try:
                blink_contact = next(blink_contact for blink_contact in self.online_contacts_group.contacts if blink_contact.contact == contact)
            except StopIteration:
                pass
            else:
                online_group_changed = blink_contact.addToOrRemoveFromOnlineGroup()
                if online_group_changed:
                    self.contactOutline.reloadItem_reloadChildren_(online_group_changed, True)

        if contact.presence.policy != 'default':
            for address in contact.uris:
                try:
                    gui_watcher = next(contact for contact in self.pending_watchers_group.contacts if contact.uri == address.uri)
                except StopIteration:
                    pass
                else:
                    self.pending_watchers_group.contacts.remove(gui_watcher)
                    self.renderPendingWatchersGroupIfNecessary()

        self.addPendingWatchers()

    @objc.python_method
    def _NH_AddressbookGroupWasActivated(self, notification):
        group = notification.sender

        positions = [g.position for g in AddressbookManager().get_groups()+VirtualGroupsManager().get_groups() if g.position is not None and g.id != 'bonjour']
        positions.sort()
        index = bisect.bisect_left(positions, group.position or 0)

        # A group whose creator asked for it goes to the top, once. Position 0
        # alone does not achieve that: several groups carry position 0 (every
        # group with an unset position is given it here), so bisect lands the
        # newcomer among them rather than above them. Promotion is consumed on
        # use, so the user's own ordering survives from then on.
        promoted = group.id in self.groups_to_promote
        if promoted:
            self.groups_to_promote.discard(group.id)
            index = 0

        if not group.position:
            position = 0
            group.position = position
            group.save()
        blink_group = BlinkGroup(name=group.name, group=group)
        self.groupsList.insert(index, blink_group)
        for contact in group.contacts:
            blink_contact = BlinkPresenceContact(contact)
            blink_contact.clone_presence_state()
            blink_group.contacts.append(blink_contact)
            self.removeContactFromBlinkGroups(contact, [self.no_group])
        blink_group.sortContacts()

        if promoted:
            # Renumber every group from its place in the list, so the new
            # order is what the next launch reads back.
            self.saveGroupPosition()

        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.nc.post_notification("BlinkGroupsHaveChanged", sender=self)

    @objc.python_method
    def logContactsForOwnAccounts(self):
        """One line per contact carrying one of this device's own account URIs.

        These are the contacts the user sees as "me", so what they hold is
        worth stating plainly rather than reconstructing from a dumped XCAP
        document. It also shows
        what the contact list is about to draw: the second line of a row is
        `detail`, and a contact whose detail reads "None" is a bug this line
        makes obvious.
        """
        try:
            accounts = set(str(account.id).lower() for account in AccountManager().get_accounts()
                           if isinstance(account, Account))
            contacts = list(AddressbookManager().get_contacts())
        except Exception as e:
            BlinkLogger().log_error('Cannot list the contacts for my own accounts: %s' % e)
            return
        if not accounts:
            # Said out loud rather than returned quietly. The first version of
            # this returned in silence when there were no accounts yet, which
            # looks exactly like the code never running -- and that is how it
            # was read when nothing appeared in the log.
            BlinkLogger().log_info('Own account contacts: no accounts configured')
            return

        found = 0
        for contact in contacts:
            uris = [str(uri.uri) for uri in contact.uris if uri.uri]
            mine = [uri for uri in uris if uri.lower() in accounts]
            if not mine:
                continue
            found += 1
            default = contact.uris.default
            BlinkLogger().log_info(
                'Own account contact: id=%s name=%r own_uris=[%s] all_uris=[%s] '
                'default=%s organization=%r'
                % (contact.id, contact.name or '', ', '.join(mine), ', '.join(uris),
                   (str(default.uri) if default is not None and default.uri else 'none'),
                   getattr(contact, 'organization', None)))
        BlinkLogger().log_info('Own account contacts: %d of %d contacts carry one of %s'
                               % (found, len(contacts), ', '.join(sorted(accounts))))

    @objc.python_method
    @run_in_gui_thread
    def promoteGroupToTop(self, group_id):
        """Move a group to the top of the list now.

        promoteGroupOnActivation only fires when a group is activated, which
        is no use for one already on screen -- the Messages group survives a
        relaunch, so on every sync but the very first it is already there and
        an activation never comes. A group that is not loaded yet falls back
        to the activation route, so a caller does not have to know which
        case it is in.
        """
        try:
            blink_group = next(group for group in self.groupsList
                               if getattr(group, 'group', None) is not None
                               and group.group.id == group_id)
        except StopIteration:
            self.promoteGroupOnActivation(group_id)
            return

        if self.groupsList.index(blink_group) == 0:
            return

        self.groupsList.remove(blink_group)
        self.groupsList.insert(0, blink_group)
        self.saveGroupPosition()
        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.nc.post_notification("BlinkGroupsHaveChanged", sender=self)

    @objc.python_method
    def promoteGroupOnActivation(self, group_id):
        """Put this group at the top of the list when it next activates.

        For a group being created now: it does not reach the model until the
        save round-trips through the file-io thread, so the caller cannot move
        it itself, and asking for it by position does not work either.
        """
        self.groups_to_promote.add(group_id)

    @objc.python_method
    def _NH_AddressbookGroupWasDeleted(self, notification):
        group = notification.sender
        try:
            blink_group = next(grp for grp in self.groupsList if grp.group == group)
        except StopIteration:
            return

        self.groupsList.remove(blink_group)
        blink_group.group = None
        self.saveGroupPosition()

        for blink_contact in blink_group.contacts:
            if not self.getBlinkGroupsForBlinkContact(blink_contact):
                self.no_group.contacts.append(blink_contact)
        self.no_group.sortContacts()
        blink_group.contacts = []

        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.nc.post_notification("BlinkGroupsHaveChanged", sender=self)

    @objc.python_method
    def _NH_AddressbookGroupDidChange(self, notification):
        group = notification.sender
        try:
            blink_group = next(grp for grp in self.groupsList if grp.group == group)
        except StopIteration:
            return

        if 'contacts' in notification.data.modified:
            added = notification.data.modified['contacts'].added
            removed = notification.data.modified['contacts'].removed
            for contact in added:
                try:
                    blink_contact = next(blink_contact for blink_contact in blink_group.contacts if blink_contact.contact == contact)
                except StopIteration:
                    blink_contact = BlinkPresenceContact(contact)
                    blink_contact.clone_presence_state()
                    blink_group.contacts.append(blink_contact)
                    self.removeContactFromBlinkGroups(contact, [self.no_group])
            for contact in removed:
                try:
                    blink_contact = next(blink_contact for blink_contact in blink_group.contacts if blink_contact.contact == contact)
                except StopIteration:
                    pass
                else:
                    blink_group.contacts.remove(blink_contact)
                    if not self.getBlinkGroupsForBlinkContact(blink_contact):
                        self.no_group.contacts.append(blink_contact)
                    else:
                        blink_contact.destroy()
            blink_group.sortContacts()
            self.no_group.sortContacts()

            # Blocked and All Contacts are mutually exclusive in the UI, so a
            # contact joining or leaving Blocked leaves or rejoins All
            # Contacts with it.
            if self.isBlockedAddressbookGroup(group):
                for contact in added:
                    self.setContactBlockedInAllContacts(contact, True)
                for contact in removed:
                    self.setContactBlockedInAllContacts(contact, False)

        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.nc.post_notification("BlinkGroupsHaveChanged", sender=self)

    @objc.python_method
    def _NH_AddressbookGroupWasCreated(self, notification):
        self.saveGroupPosition()

    @objc.python_method
    def _NH_VirtualGroupWasActivated(self, notification):
        group = notification.sender
        settings = SIPSimpleSettings()

        positions = [g.position for g in AddressbookManager().get_groups()+VirtualGroupsManager().get_groups() if g.position is not None and g.id != 'bonjour']
        positions.sort()
        
        index = bisect.bisect_left(positions, group.position or 0)

        if group.id == "all_contacts":
            if not group.position:
                group.position = max(len(self.groupsList)-1, 0)
                group.save()
            self.groupsList.insert(index, self.all_contacts_group)
        elif group.id == "no_group":
            if settings.contacts.enable_no_group:
                if not group.position:
                    group.position = max(len(self.groupsList)-1, 0)
                    group.save()
                self.groupsList.insert(index, self.no_group)
        elif group.id == "unread":
            # the stored Unread group of an earlier build: the one there is now
            # (UnreadBlinkGroup) has no record. The old one goes, or the generic
            # branch below would bring it back as an empty group.
            group.delete()
            return
        elif group.id == "blocked_contacts":
            # the virtual presence-block group is gone: presence blocks are members
            # of the replicated Blocked group (HistoryManager.sync_blocked_with_policies)
            pass
        elif group.id == "online_contacts":
            if settings.contacts.enable_online_group:
                if not group.position:
                    group.position = max(len(self.groupsList)-1, 0)
                    group.save()
                self.groupsList.insert(index, self.online_contacts_group)
        elif group.id == "pending_watchers":
            group.position = 0
            group.save()
            self.groupsList.insert(0, self.pending_watchers_group)
        elif group.id == "bonjour":
            if not group.position:
                group.position = 0 if self.pending_watchers_group not in self.groupsList else 1
                group.save()
        elif group.id == "addressbook":
            if settings.contacts.enable_address_book:
                if not group.position:
                    group.position = max(len(self.groupsList)-1, 0)
                    group.save()
                self.addressbook_group.loadAddressBook()
                self.groupsList.insert(index, self.addressbook_group)
            else:
                return
        elif group.id == "missed":
            if NSApp.delegate().history_enabled and settings.contacts.enable_missed_calls_group:
                if not group.position:
                    group.position = max(len(self.groupsList)-1, 0)
                    group.save()
                self.missed_calls_group.load_contacts()
                self.groupsList.insert(index, self.missed_calls_group)
            else:
                return
        elif group.id == "voicemail":
            if settings.contacts.enable_voicemail_group:
                if not group.position:
                    group.position = max(len(self.groupsList)-1, 0)
                    group.save()
                self.voicemail_group.load_contacts()
                self.groupsList.insert(index, self.voicemail_group)
            else:
                return
        elif group.id == "outgoing":
            if NSApp.delegate().history_enabled and settings.contacts.enable_outgoing_calls_group:
                if not group.position:
                    group.position = max(len(self.groupsList)-1, 0)
                    group.save()
                self.outgoing_calls_group.load_contacts()
                self.groupsList.insert(index, self.outgoing_calls_group)
            else:
                return
        elif group.id == "incoming":
            if NSApp.delegate().history_enabled and settings.contacts.enable_incoming_calls_group:
                if not group.position:
                    group.position = max(len(self.groupsList)-1, 0)
                    group.save()
                self.incoming_calls_group.load_contacts()
                self.groupsList.insert(index, self.incoming_calls_group)
            else:
                return
        else:
            if not group.position:
                group.position = max(len(self.groupsList)-1, 0)
                group.save()
            blink_group = VirtualBlinkGroup(name=group.name)
            blink_group.group = group
            self.groupsList.insert(index, blink_group)

        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.nc.post_notification("BlinkGroupsHaveChanged", sender=self)

    @objc.python_method
    def _NH_VirtualGroupWasDeleted(self, notification):
        group = notification.sender
        try:
            blink_group = next(grp for grp in self.groupsList if grp.group == group)
        except StopIteration:
            return

        self.groupsList.remove(blink_group)
        self.saveGroupPosition()

        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.nc.post_notification("BlinkGroupsHaveChanged", sender=self)

    @objc.python_method
    def _NH_VirtualGroupDidChange(self, notification):
        group = notification.sender
        try:
            next(grp for grp in self.groupsList if grp.group == group)
        except StopIteration:
            return

        self.nc.post_notification("BlinkContactsHaveChanged", sender=self)
        self.nc.post_notification("BlinkGroupsHaveChanged", sender=self)

