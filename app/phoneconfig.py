"""Build, read and check Cisco SEP<MAC>.cnf.xml files (79xx phones on SIP firmware)."""
import hashlib
import re
import uuid
import xml.etree.ElementTree as ET

# model -> number of programmable buttons
MODELS = {
    "7906": 1, "7911": 1, "7941": 2, "7942": 2, "7945": 2,
    "7961": 6, "7962": 6, "7965": 6, "7970": 8, "7971": 8, "7975": 8,
}

GRAY_SCREENS = ("7941", "7942", "7961", "7962")  # the ones the wallpapers fit

DEFAULT_SETTINGS = {
    "pbx_address": "192.0.2.10",
    "sip_port": 5060,
    "transport": "udp",
    "ntp_server": "",
    "timezone": "Eastern Standard/Daylight Time",
    "date_format": "M/D/YA",
    "voicemail_number": "*97",
    "codec": "g711ulaw",
    "default_load": "SIP42.9-4-2SR3-1S",
    "web_access": True,
    "admin_password": "",
    "dial_rules": [{"match": "*", "timeout": 5}],
    "transfer_on_hangup": False,
    "phonebook_on": True,
    "phonebook": [],
    "app_address": "",
    "default_wallpaper": "",
    "default_ring": "",
    "extras": [],
}

# A 7942 ignores dndControl 2 (off for good), so phones that must never be on Do Not Disturb get
# a set of on-screen buttons without it. A 7942 also ignored a file that defined only the buttons
# in use, so all of them are defined here, as in the files other people use.
SOFTKEY_FILE = "softkeys-nodnd.xml"
SOFTKEYS = {  # name -> tag, event, help
    "Undefined": (0, 0, 0), "Redial": (1, 1, 301), "NewCall": (2, 2, 302), "Hold": (3, 3, 303),
    "Transfer": (4, 4, 304), "CFwdAll": (5, 5, 305), "<<": (8, 8, 308), "EndCall": (9, 9, 309),
    "Resume": (10, 10, 310), "Answer": (11, 11, 311), "Confrn": (13, 13, 313),
    "Park": (14, 14, 314), "Join": (15, 15, 315), "MeetMe": (16, 16, 316),
    "PickUp": (17, 17, 317), "GPickUp": (18, 18, 318), "RmLstC": (57, 19, 319),
    "DND": (63, 69, 369), "CallBack": (65, 20, 320), "QRT": (75, 22, 322), "MCID": (76, 27, 327),
    "Select": (78, 29, 329), "ConfList": (79, 30, 330), "iDivert": (80, 31, 331),
    "OPickUp": (91, 34, 334), "HLog": (92, 35, 335), "AbbrDial": (7740, 71, 371),
    "Record": (7747, 74, 374)}
SOFTKEY_SETS = {
    "On Hook": ("Redial", "NewCall", "CFwdAll"), "Off Hook": ("Redial", "EndCall"),
    "Off Hook With Feature": ("Redial", "EndCall"), "Digits After First": ("<<", "EndCall"),
    "Ring Out": ("Undefined", "EndCall"), "Connected": ("Hold", "EndCall", "Transfer", "Confrn"),
    "Connected No Feature": ("Undefined", "EndCall"),
    "Connected Transfer": ("Undefined", "EndCall", "Transfer"),
    "Connected Conference": ("Undefined", "EndCall", "Confrn"),
    "On Hold": ("Resume", "NewCall"), "Ring In": ("Answer",)}

# How a line behaves on an incoming call: name -> value in the config file
RING_MODES = {"ring": 4, "once": 3, "flash": 2, "silent": 1, "beep": 5}

DATE_FORMATS = ["M/D/YA", "D/M/YA", "Y/M/DA", "M/D/Y", "D/M/Y", "Y/M/D"]
TIMEZONES = [
    "Newfoundland Standard/Daylight Time", "Atlantic Standard/Daylight Time",
    "Eastern Standard/Daylight Time", "Central Standard/Daylight Time",
    "Canada Central Standard Time",
    "Mountain Standard/Daylight Time", "US Mountain Standard Time",
    "Pacific Standard/Daylight Time", "Alaskan Standard/Daylight Time",
    "Hawaiian Standard Time", "GMT Standard/Daylight Time",
    "W. Europe Standard/Daylight Time", "E. Europe Standard/Daylight Time",
    "AUS Eastern Standard/Daylight Time", "New Zealand Standard/Daylight Time",
]
CODECS = ["g711ulaw", "g711alaw", "g729a", "none"]

# Longest text a phone accepts. One field over its limit makes it reject the whole file with
# "Error verifying config info". The limits are from usecallmanager.nz/sepmac-cnf-xml.html,
# except phoneLabel: it is documented as 12, but 11 is the longest seen working on a 7942.
# Only models seen to need them are listed. Other models have no length check.
LIMITS = {"7942": {"phoneLabel": 11, "featureLabel": 30, "displayName": 30, "name": 30,
                   "authName": 30, "authPassword": 30}}
FIELD_NAMES = {"phoneLabel": "phone name", "featureLabel": "button label",
               "displayName": "caller name", "name": "extension", "authName": "auth name",
               "authPassword": "secret"}
_HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_USER = re.compile(r"[A-Za-z0-9_.+*#-]{1,32}")
_PATH = re.compile(r"[A-Za-z][A-Za-z0-9]*(/[A-Za-z][A-Za-z0-9]*)*")
_LOAD = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


class Invalid(Exception):
    """User input that can't be saved. `errors` maps field name -> message."""

    def __init__(self, errors):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


def normalize_mac(value):
    text = re.sub(r"^SEP", "", str(value or "").strip().upper())
    text = re.sub(r"[\s:.\-]", "", text)
    return text if re.fullmatch(r"[0-9A-F]{12}", text) else None


def filename(mac):
    return f"SEP{mac}.cnf.xml"


def _text(value, limit=64):
    return _XML_BAD.sub("", str(value if value is not None else "")).strip()[:limit]


def _limited(value, tag, limits, errors, key):
    """Clean a text field and report it when the phone would reject its length."""
    text = _text(value, 1000)
    if len(text) > limits.get(tag, 1000):
        errors[key] = (f"This has {len(text)} characters. Use {limits[tag]} or fewer, "
                       "or the phone rejects its config.")
    return text


def too_long(root, model):
    """Describe each text in a config file that is over the model's limit."""
    limits = LIMITS.get(model, {})
    found = [("phoneLabel", el) for el in root.iterfind("sipProfile/phoneLabel")]
    for line in root.iterfind("sipProfile/sipLines/line"):
        found += [(el.tag, el) for el in line if el.tag in FIELD_NAMES]
    return [f"The {FIELD_NAMES[tag]} has {len(el.text.strip())} characters, and the phone "
            f"accepts {limits[tag]} at most."
            for tag, el in found if tag in limits and len((el.text or "").strip()) > limits[tag]]


def clean_extras(raw, errors):
    """Extra config elements given as a path under <device> and a value."""
    out = []
    for i, item in enumerate(raw or []):
        path = _text(item.get("path"), 120).strip("/").removeprefix("device/")
        if not path:
            continue
        if not _PATH.fullmatch(path):
            errors[f"extras.{i}"] = "Use element names with slashes, such as sipProfile/enableVad."
        elif path.startswith(("sipProfile/sipLines", "devicePool/callManagerGroup")) or path in (
                "sipProfile", "devicePool", "vendorConfig", "commonProfile", "versionStamp"):
            errors[f"extras.{i}"] = "This part of the file is built from the form."
        elif path == "sipProfile/phoneLabel":
            errors[f"extras.{i}"] = "Set this with the phone's Name field."
        else:
            out.append({"path": path, "value": _text(item.get("value"), 256)})
    return out


def clean_settings(raw):
    errors, out = {}, {}
    get = lambda k: raw.get(k, DEFAULT_SETTINGS[k])
    out["pbx_address"] = _text(get("pbx_address"), 253)
    if not _HOST.fullmatch(out["pbx_address"]):
        errors["pbx_address"] = "Enter an IP address or host name."
    try:
        out["sip_port"] = int(get("sip_port"))
        if not 1 <= out["sip_port"] <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        errors["sip_port"] = "Enter a port from 1 to 65535."
    out["ntp_server"] = _text(get("ntp_server"), 253)
    if out["ntp_server"] and not _HOST.fullmatch(out["ntp_server"]):
        errors["ntp_server"] = "Enter an IP address or host name, or leave it empty."
    elif len(out["ntp_server"]) > 50:
        errors["ntp_server"] = "The phone accepts 50 characters at most."
    for key, allowed in (("transport", ("udp", "tcp")), ("date_format", DATE_FORMATS),
                         ("codec", CODECS)):
        out[key] = get(key)
        if out[key] not in allowed:
            errors[key] = "Pick one from the list."
    out["timezone"] = _text(get("timezone"))
    if not out["timezone"]:
        errors["timezone"] = "Pick a time zone."
    out["voicemail_number"] = _text(get("voicemail_number"), 32)
    if out["voicemail_number"] and not _USER.fullmatch(out["voicemail_number"]):
        errors["voicemail_number"] = "Use digits, * and # only."
    out["default_load"] = clean_load(get("default_load"), errors, "default_load")
    out["web_access"] = bool(get("web_access"))
    out["admin_password"] = _text(get("admin_password"), 32)
    rules = []
    for i, rule in enumerate(get("dial_rules") or []):
        match = _text(rule.get("match"), 64)
        if not match:
            continue
        try:
            timeout = int(rule.get("timeout", 5))
            if not 0 <= timeout <= 60:
                raise ValueError
        except (TypeError, ValueError):
            errors[f"dial_rules.{i}"] = "Wait time must be 0 to 60 seconds."
            continue
        rules.append({"match": match, "timeout": timeout})
    out["dial_rules"] = rules or [{"match": "*", "timeout": 5}]
    out["transfer_on_hangup"] = bool(get("transfer_on_hangup"))
    out["phonebook_on"] = bool(get("phonebook_on"))
    out["app_address"] = _text(get("app_address"), 253)
    if out["app_address"] and not _HOST.fullmatch(out["app_address"]):
        errors["app_address"] = "Enter an IP address or host name, or leave it empty."
    for key in ("default_wallpaper", "default_ring"):
        out[key] = _text(get(key))
        if out[key] and not out["web_access"]:
            errors[key] = "This needs each phone's own web page. Turn it on under Passwords and access."
    book = []
    for i, entry in enumerate(get("phonebook") or []):
        name, number = _text(entry.get("name"), 32), _text(entry.get("number"), 32)
        if not name and not number:
            continue
        number = re.sub(r"[\s().-]", "", number)
        if not name or not _USER.fullmatch(number):
            errors[f"phonebook.{i}"] = "Enter a name and a number."
            continue
        book.append({"name": name, "number": number})
    out["phonebook"] = book
    out["extras"] = clean_extras(get("extras"), errors)
    if errors:
        raise Invalid(errors)
    return out


def clean_load(value, errors, key):
    load = re.sub(r"\.loads$", "", _text(value))
    if load and not _LOAD.fullmatch(load):
        errors[key] = "Use the load name, such as SIP42.9-4-2SR3-1S."
    return load


def web_on(phone, s):
    """Whether this phone's own web page is on. Commands reach the phone through it."""
    return {"on": True, "off": False}.get(phone.get("web_page"), s["web_access"])


def unlock_password(phone, s):
    mode = phone.get("password_mode", "default")
    return s["admin_password"] if mode == "default" else phone["admin_password"] if mode == "own" else ""


def clean_phone(raw):
    errors, out = {}, {}
    out["mac"] = normalize_mac(raw.get("mac"))
    if not out["mac"]:
        errors["mac"] = "Enter the 12-digit MAC from the sticker on the back of the phone."
    out["model"] = str(raw.get("model", "7942"))
    if out["model"] not in MODELS:
        errors["model"] = "Pick a model from the list."
    limits = LIMITS.get(out["model"], {})
    out["label"] = _limited(raw.get("label"), "phoneLabel", limits, errors, "label")
    out["load"] = clean_load(raw.get("load"), errors, "load")
    out["dnd"] = raw.get("dnd") or "user"
    if out["dnd"] not in ("user", "off"):
        errors["dnd"] = "Pick one from the list."
    out["web_page"] = raw.get("web_page") or "default"
    if out["web_page"] not in ("default", "on", "off"):
        errors["web_page"] = "Pick one from the list."
    out["password_mode"] = raw.get("password_mode") or "default"
    if out["password_mode"] not in ("default", "own", "none"):
        errors["password_mode"] = "Pick one from the list."
    out["admin_password"] = _text(raw.get("admin_password"), 32) if out["password_mode"] == "own" else ""
    if out["password_mode"] == "own" and not out["admin_password"]:
        errors["admin_password"] = "Enter a password, or pick another choice."
    out["extras"] = clean_extras(raw.get("extras"), errors)
    custom = raw.get("custom_xml") or None
    if custom is not None:
        custom = str(custom)
        try:
            long = too_long(parse_xml(custom), out["model"])
            if long:
                raise ValueError(" ".join(long))
        except ValueError as exc:
            errors["custom_xml"] = str(exc)
    out["custom_xml"] = custom

    buttons = []
    for i, b in enumerate(raw.get("buttons") or []):
        kind, at = b.get("type", "line"), f"buttons.{i}."
        if kind == "line":
            item = {
                "type": "line",
                "extension": _limited(b.get("extension"), "name", limits, errors, at + "extension"),
                "password": _XML_BAD.sub("", str(b.get("password") or "")),
                "auth_name": _limited(b.get("auth_name"), "authName", limits, errors, at + "auth_name"),
                "display_name": _limited(b.get("display_name"), "displayName", limits, errors,
                                         at + "display_name"),
                "label": _limited(b.get("label"), "featureLabel", limits, errors, at + "label"),
                "ring_idle": b.get("ring_idle") or "ring",
                "ring_busy": b.get("ring_busy") or "beep",
            }
            for key in ("ring_idle", "ring_busy"):
                if item[key] not in RING_MODES:
                    errors[at + key] = "Pick one from the list."
            if at + "extension" not in errors and not _USER.fullmatch(item["extension"]):
                errors[at + "extension"] = "Enter the extension number from FreePBX."
            if at + "auth_name" not in errors and item["auth_name"] and not _USER.fullmatch(item["auth_name"]):
                errors[at + "auth_name"] = "Letters, digits and _ . - only."
            if not item["password"]:
                errors[at + "password"] = "Enter the extension's secret from FreePBX."
            _limited(item["password"], "authPassword", limits, errors, at + "password")
        elif kind == "speeddial":
            item = {"type": "speeddial", "number": _text(b.get("number"), 40),
                    "label": _limited(b.get("label"), "featureLabel", limits, errors, at + "label")}
            if not _USER.fullmatch(item["number"]):
                errors[at + "number"] = "Enter the number to dial."
        elif kind == "empty":
            item = {"type": "empty"}
        else:
            errors[at + "type"] = "Pick a button type."
            continue
        buttons.append(item)
    while buttons and buttons[-1]["type"] == "empty":
        buttons.pop()
    out["buttons"] = buttons
    if custom is None:
        if len(buttons) > MODELS.get(out["model"], 99):
            errors["buttons"] = f"The {out['model']} has {MODELS[out['model']]} buttons."
        if not buttons or buttons[0]["type"] != "line":
            errors["buttons"] = "The first button must be a line."
    if errors:
        raise Invalid(errors)
    return out


def _add(parent, tag, value=None, **attrs):
    el = ET.SubElement(parent, tag, {k: str(v) for k, v in attrs.items()})
    if value is not None:
        el.text = "true" if value is True else "false" if value is False else str(value)
    return el


def _many(parent, pairs):
    for tag, value in pairs:
        _add(parent, tag, value)


def build_softkeys():
    """The on-screen buttons without Do Not Disturb."""
    root = ET.Element("softKeyCfg")
    _add(root, "versionStamp", str(uuid.uuid5(uuid.NAMESPACE_OID, repr((SOFTKEYS, SOFTKEY_SETS)))))
    types, sets = _add(root, "typeSoftKey"), _add(root, "softKeySets")
    for name, values in SOFTKEYS.items():
        _many(_add(types, "softKeyDef", keyID=name), zip(("tag", "eventID", "helpID"), values))
    for name, keys in SOFTKEY_SETS.items():
        el = _add(sets, "softKeySet", id=name)
        for key in keys:
            _add(el, "softKey", keyID=key)
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def build_phone(phone, s, directory_url="", auth_url=""):
    """Return the config file text for one phone."""
    if phone.get("custom_xml"):
        return phone["custom_xml"]
    d = ET.Element("device")
    _many(d, [("fullConfig", True), ("deviceProtocol", "SIP")])

    pool = _add(d, "devicePool")
    dt = _add(pool, "dateTimeSetting")
    _many(dt, [("dateTemplate", s["date_format"]), ("timeZone", s["timezone"])])
    if s["ntp_server"]:
        ntp = _add(_add(dt, "ntps"), "ntp")
        _many(ntp, [("name", s["ntp_server"]), ("ntpMode", "Unicast")])
    members = _add(_add(pool, "callManagerGroup"), "members")
    cm = _add(_add(members, "member", priority=0), "callManager")
    ports = _add(cm, "ports")
    _many(ports, [("ethernetPhonePort", 2000), ("sipPort", s["sip_port"]),
                  ("securedSipPort", 5061)])
    _add(cm, "processNodeName", s["pbx_address"])

    sip = _add(d, "sipProfile")
    _many(_add(sip, "sipProxies"), [
        ("backupProxy", ""), ("backupProxyPort", ""), ("emergencyProxy", ""),
        ("emergencyProxyPort", ""), ("outboundProxy", ""), ("outboundProxyPort", ""),
        ("registerWithProxy", True)])
    _many(_add(sip, "sipCallFeatures"), [
        ("cnfJoinEnabled", True), ("callForwardURI", "x-serviceuri-cfwdall"),
        ("callPickupURI", "x-cisco-serviceuri-pickup"),
        ("callPickupListURI", "x-cisco-serviceuri-opickup"),
        ("callPickupGroupURI", "x-cisco-serviceuri-gpickup"),
        ("meetMeServiceURI", "x-cisco-serviceuri-meetme"),
        ("abbreviatedDialURI", "x-cisco-serviceuri-abbrdial"),
        ("rfc2543Hold", False), ("callHoldRingback", 2), ("localCfwdEnable", True),
        ("semiAttendedTransfer", True), ("anonymousCallBlock", 2), ("callerIdBlocking", 2),
        ("dndControl", 0), ("remoteCcEnable", True)])
    _many(_add(sip, "sipStack"), [
        ("sipInviteRetx", 6), ("sipRetx", 10), ("timerInviteExpires", 180),
        ("timerRegisterExpires", 3600), ("timerRegisterDelta", 5),
        ("timerKeepAliveExpires", 120), ("timerSubscribeExpires", 120),
        ("timerSubscribeDelta", 5), ("timerT1", 500), ("timerT2", 4000),
        ("maxRedirects", 70), ("remotePartyID", True), ("userInfo", "None")])
    first = next((b for b in phone["buttons"] if b["type"] == "line"), {})
    _many(sip, [
        ("autoAnswerTimer", 1), ("autoAnswerAltBehavior", False), ("autoAnswerOverride", True),
        ("transferOnhookEnabled", s["transfer_on_hangup"]), ("enableVad", False),
        ("preferredCodec", s["codec"]), ("dtmfAvtPayload", 101), ("dtmfDbLevel", 3),
        ("dtmfOutofBand", "avt"), ("alwaysUsePrimeLine", False),
        ("alwaysUsePrimeLineVoiceMail", False), ("kpml", 0), ("natEnabled", False),
        ("natAddress", ""), ("phoneLabel", phone["label"] or first.get("extension", "")),
        ("stutterMsgWaiting", 1), ("callStats", False),
        ("silentPeriodBetweenCallWaitingBursts", 10), ("disableLocalSpeedDialConfig", False),
        ("startMediaPort", 16384), ("stopMediaPort", 32766)])
    lines = _add(sip, "sipLines")
    line_index = 0
    for n, b in enumerate(phone["buttons"], 1):
        if b["type"] == "line":
            line_index += 1
            el = _add(lines, "line", button=n, lineIndex=line_index)
            ext = b["extension"]
            _many(el, [
                ("featureID", 9), ("featureLabel", b["label"] or ext),
                ("proxy", "USECALLMANAGER"), ("port", s["sip_port"]), ("name", ext),
                ("displayName", b["display_name"] or ext)])
            _add(_add(el, "autoAnswer"), "autoAnswerEnabled", 2)
            _many(el, [
                ("callWaiting", 3), ("authName", b["auth_name"] or ext),
                ("authPassword", b["password"]), ("sharedLine", False),
                ("messageWaitingLampPolicy", 1), ("messagesNumber", s["voicemail_number"]),
                ("ringSettingIdle", RING_MODES[b.get("ring_idle", "ring")]),
                ("ringSettingActive", RING_MODES[b.get("ring_busy", "beep")]), ("contact", ext)])
            _many(_add(el, "forwardCallInfoDisplay"), [
                ("callerName", True), ("callerNumber", False),
                ("redirectedNumber", False), ("dialedNumber", True)])
        elif b["type"] == "speeddial":
            el = _add(lines, "line", button=n)
            _many(el, [("featureID", 2), ("featureLabel", b["label"] or b["number"]),
                       ("speedDialNumber", b["number"])])
    _many(sip, [("voipControlPort", 5060), ("dscpForAudio", 184),
                ("ringSettingBusyStationPolicy", 0), ("dialTemplate", "dialplan.xml")])
    if phone.get("dnd") == "off":
        _add(sip, "softKeyFile", SOFTKEY_FILE)

    _many(_add(d, "commonProfile"), [
        ("phonePassword", unlock_password(phone, s)), ("backgroundImageAccess", True),
        ("callLogBlfEnabled", 1)])
    load = phone["load"] or s["default_load"]
    _add(d, "loadInformation", load)
    _many(_add(d, "vendorConfig"), [
        ("disableSpeaker", False), ("disableSpeakerAndHeadset", False), ("pcPort", 0),
        ("settingsAccess", 1), ("garp", 0), ("voiceVlanAccess", 0), ("videoCapability", 0),
        ("autoSelectLineEnable", 0), ("webAccess", 0 if web_on(phone, s) else 1),
        ("sshAccess", 1), ("spanToPCPort", 1), ("loggingDisplay", 1), ("loadServer", "")])
    stamp = _add(d, "versionStamp", "")
    _many(d, [
        ("deviceSecurityMode", 1), ("authenticationURL", auth_url), ("directoryURL", directory_url),
        ("idleURL", ""), ("informationURL", ""), ("messagesURL", ""), ("proxyServerURL", ""),
        ("servicesURL", ""), ("dscpForSCCPPhoneConfig", 96), ("dscpForSCCPPhoneServices", 0),
        ("dscpForCm2Dvce", 96), ("transportLayerProtocol", 1 if s["transport"] == "tcp" else 2),
        ("capfAuthMode", 0), ("encrConfig", False)])
    if phone.get("dnd") == "off":  # in case it gets turned on anyway: calls beep
        _add(d, "dndCallAlert", 5)
    if auth_url:  # lets this app send the phone commands
        _add(d, "phonePersonalization", 1)
    for item in [*s["extras"], *phone.get("extras", [])]:
        el = d
        for tag in item["path"].split("/"):
            child = el.find(tag)
            el = _add(el, tag) if child is None else child
        if len(el) == 0:  # never flatten an element that holds others
            el.text = item["value"]
    # Last guard, for the extension used as a name and for phones saved by older versions.
    limits = LIMITS.get(phone["model"], {})
    for tag in {"phoneLabel", "featureLabel", "displayName"} & limits.keys():
        for el in d.iter(tag):
            el.text = (el.text or "")[:limits[tag]].rstrip()
    # The stamp follows the content, so an unchanged phone always gives the same file.
    stamp.text = hashlib.sha256(ET.tostring(d)).hexdigest()[:16]
    return _dump(d)


def build_dialplan(settings):
    root = ET.Element("DIALTEMPLATE")
    for r in settings["dial_rules"]:
        ET.SubElement(root, "TEMPLATE", MATCH=r["match"], Timeout=str(r["timeout"]))
    return _dump(root)


PAGE = 32  # the most entries a phone accepts in one list


def build_directory_menu(url, count):
    root = ET.Element("CiscoIPPhoneMenu")
    _many(root, [("Title", "Phone book"), ("Prompt", "Pick a list")])
    for page in range(max(1, -(-count // PAGE))):
        name = "Phone book" if page == 0 else f"Phone book {page + 1}"
        _many(_add(root, "MenuItem"), [("Name", name), ("URL", f"{url}/{page + 1}")])
    return _dump(root)


def build_directory(entries, page):
    root = ET.Element("CiscoIPPhoneDirectory")
    _many(root, [("Title", "Phone book"), ("Prompt", "Pick someone to call")])
    for e in entries[(page - 1) * PAGE:page * PAGE]:
        _many(_add(root, "DirectoryEntry"), [("Name", e["name"]), ("Telephone", e["number"])])
    return _dump(root)


def _dump(root):
    ET.indent(root, "  ")
    body = ET.tostring(root, encoding="unicode", short_empty_elements=False)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n"


def parse_xml(text):
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.I):
        raise ValueError("The file can't contain a DOCTYPE or entities.")
    try:
        root = ET.fromstring(text.strip().encode("utf-8"))
    except (ET.ParseError, ValueError, LookupError) as exc:
        raise ValueError(f"This isn't valid XML: {exc}") from None
    if root.tag != "device":
        raise ValueError("A phone config has to start with <device>.")
    return root


def read_phone(text, mac, settings):
    """Turn an existing file into form fields, plus notes on what differs from Settings."""
    root = parse_xml(text)
    val = lambda el, path: (el.findtext(path) or "").strip()
    buttons, notes = {}, []
    modes = {str(v): k for k, v in RING_MODES.items()}
    for el in root.iterfind("sipProfile/sipLines/line"):
        try:
            n = int(el.get("button") or 0)
        except ValueError:
            continue
        if not 1 <= n <= max(MODELS.values()):
            continue
        feature = val(el, "featureID")
        if feature == "9":
            ext = val(el, "name")
            if not ext:
                continue
            auth = val(el, "authName")
            buttons[n] = {
                "type": "line", "extension": ext, "password": el.findtext("authPassword") or "",
                "auth_name": "" if auth == ext else auth,
                "display_name": val(el, "displayName"), "label": val(el, "featureLabel"),
                "ring_idle": modes.get(val(el, "ringSettingIdle"), "ring"),
                "ring_busy": modes.get(val(el, "ringSettingActive"), "beep")}
        elif feature in ("2", "21"):
            buttons[n] = {"type": "speeddial", "number": val(el, "speedDialNumber"),
                          "label": val(el, "featureLabel")}
            if feature == "21":
                notes.append(f"Button {n} is a busy-lamp key. It comes in as a plain speed dial.")
        else:
            notes.append(f"Button {n} uses feature {feature or '(none)'}, which isn't supported "
                         "here, so it was skipped.")
    load = val(root, "loadInformation")
    match = re.match(r"SIP(\d\d)\.", load)
    family = {"42": "7942", "45": "7945", "41": "7941", "75": "7975", "70": "7970", "11": "7911"}
    model = family.get(match.group(1), "7942") if match else "7942"
    # The firmware family covers a small and a large model; use the large one if needed.
    if buttons and max(buttons) > MODELS[model]:
        model = {"7942": "7962", "7945": "7965", "7941": "7961"}.get(model, model)
    compare = [
        ("PBX address", val(root, "devicePool/callManagerGroup/members/member/callManager/processNodeName"),
         settings["pbx_address"]),
        ("SIP port", val(root, "devicePool/callManagerGroup/members/member/callManager/ports/sipPort"),
         str(settings["sip_port"])),
        ("Time zone", val(root, "devicePool/dateTimeSetting/timeZone"), settings["timezone"]),
    ]
    for name, theirs, ours in compare:
        if theirs and theirs != ours:
            notes.append(f"{name} in this file is {theirs}. Saving changes it to {ours}, "
                         "from Settings.")
    notes += [f"{problem} Shorten it before you save." for problem in too_long(root, model)]
    phone = {
        "mac": mac, "model": model, "label": val(root, "sipProfile/phoneLabel"),
        "dnd": "off" if val(root, "sipProfile/softKeyFile") == SOFTKEY_FILE else "user",
        "load": "" if load == settings["default_load"] else load, "custom_xml": None, "extras": [],
        "buttons": [buttons.get(i, {"type": "empty"}) for i in range(1, max(buttons, default=0) + 1)],
    }
    return phone, notes


def mask(text):
    return re.sub(r"(<(authPassword|phonePassword|sshPassword)>)[^<]+(</)", r"\1••••••\3", text)
