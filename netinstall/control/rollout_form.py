"""The control page's rollout form (pi-forge#117): the settings a rollout
may set, generated from Imager's registry (shared/imager_settings.py) for the
manifest entry of the image and release it installs, and pre-filled from the
device view.

    build(offer, settings, facts, release_date)
                                    the Form: a field for every setting the
                                    entry offers, and every other setting
                                    listed with why it is not on the form
    parse(form, fields, taken)      the settings a POST of the form sets
    logged(settings)                what the log says of them
    describe(values)                what a rollout in the Secret sets, for
                                    the page

offer is what the registry's gating function gives for the entry
(netinstall_devices.release_offer, the same the server checks rollouts
against, pi-forge#116), settings and facts those of the device view: the
shown settings by their devices.yaml field, and the facts of the others
(whether a password or a passphrase is set, the SSH keys' fingerprints).
release_date is the entry's, which picks how a login password is hashed.

Every field has "keep the device's setting" as its default, and a POST sets
only the fields that aren't kept, by their rollout field, named as in
devices.yaml (netinstall_devices.merge_rollout):

    booleans       keep, on or off
    choices        keep, or one of the choices the entry offers
    text           pre-filled with the device's value, which keeps it;
                   another value sets it, and empty clears it where the
                   device settings may leave it out (time zone, keyboard)
    secrets        always empty, which keeps the device's
    passwords      a password and its confirmation, as on Imager's user page,
                   always empty: both empty keep the device's; the same
                   password in both is hashed at once as Imager's
                   cryptPassword does (imager_password, pi-forge#118), and
                   the rollout holds only the hash
    SSH keys       one public key per line; empty keeps the device's
    Wi-Fi          keep, set or none: no Wi-Fi

A field the entry doesn't allow is refused, never dropped, and so is one the
page doesn't know. For an entry that declares user_required, a POST whose
merged settings would have no user name or no password hash is refused: the
device's password counts when the device view says it is set. Errors name
the setting, never a value, and the log names the settings set, and says
"password": true for a login password, never its hash.
"""
from dataclasses import dataclass
from http import HTTPStatus

import imager_password
import imager_settings as registry
from install_state import Refused
import netinstall_devices

KEEP, ON, OFF, SET, NO = "keep", "on", "off", "set", "none"
BOOLEAN_CHOICES = (KEEP, ON, OFF)
# A mapping of settings that a device has or not, such as its Wi-Fi.
MODE_CHOICES = (KEEP, SET, NO)
SET_WITH_THIS_ROLLOUT = "set with this rollout"

# The name of a password field's confirmation: the field's and this.
CONFIRM = ".confirm"
# The fields of a form beyond one per rollout setting: the confirmations.
CONFIRMATIONS = sum(setting.field.kind == registry.PASSWORD for setting in netinstall_devices.ROLLOUT_SETTINGS.values())
# The settings user_required needs (Imager's UserCustomizationStep).
USER_NAME = registry.SETTINGS["user_name"].rollout_field
PASSWORD = registry.SETTINGS["password"].rollout_field
USER_REQUIRED = ("This image has no account you can sign in with until the rollout gives it one, so a user name "
                 "and a login password are required (user_required)")
# The mappings that a device's settings may leave out as a whole, but that
# need some of their fields when given: the Wi-Fi. Their form has a mode of
# its own: keep, set or none.
MODE_GROUPS = tuple(
    top for top, leaves in netinstall_devices.GROUPS.items()
    if top not in netinstall_devices.REQUIRED
    and any(f"{top}.{leaf}" in netinstall_devices.REQUIRED_LEAVES for leaf in leaves)
)
# The label of each mode group, above its fields.
GROUP_LABELS = {"wifi": "Wi-Fi"}
# Text taken as typed: an SSID may begin or end with a space.
VERBATIM = ("wifi.ssid",)
# What a setting does, by the entry's init_format.
EFFECTS = {registry.RASPBERRY_PI_OS: "raspberry_pi_os", registry.NIXOS: "nixos"}

# A field left as it was.
_KEPT = object()


@dataclass(frozen=True)
class Field:
    """One setting's field. current is the device's value for a shown
    setting (None when it is not set or unknown), and the device view's
    fact for the others; choices are those the entry offers."""

    setting: registry.Setting
    name: str
    current: object
    choices: tuple = ()
    # The mode group it belongs to, such as wifi, or "".
    group: str = ""

    @property
    def kind(self):
        return self.setting.field.kind

    @property
    def clearable(self):
        """Whether empty text clears it: the device settings may leave it out."""
        return self.name not in netinstall_devices.REQUIRED and self.name not in netinstall_devices.REQUIRED_LEAVES

    @property
    def inputs(self):
        """The names of its inputs in the form: a password's and its
        confirmation's, or the field's alone."""
        return (self.name, self.name + CONFIRM) if self.kind == registry.PASSWORD else (self.name,)


@dataclass(frozen=True)
class Group:
    """A mode group's choice: keep, set or none. required are the fields
    that set mode needs; present whether the device has one now."""

    name: str
    label: str
    none: str
    required: tuple
    present: bool


@dataclass(frozen=True)
class Form:
    init_format: str
    # The manifest entry's, which picks how a login password is hashed.
    release_date: str
    fields: tuple
    groups: tuple
    # Offered settings without a field of their own: rules such as
    # user_required.
    rules: tuple
    # imager_settings.SettingOffer of the settings the entry doesn't offer,
    # those it offers and pi-forge excludes, and those not supported yet.
    not_offered: tuple
    excluded: tuple
    not_supported_yet: tuple
    # imager_settings.CapabilityOffer of the capabilities the entry
    # declares that pi-forge doesn't support yet, known or not.
    unsupported_capabilities: tuple
    # {rollout field: imager_settings.SettingOffer} of every setting.
    offers: dict

    @property
    def family(self):
        return registry.FAMILIES.get(self.init_format, self.init_format)

    @property
    def hashing(self):
        """How a login password is hashed for the entry, as Imager does
        (imager_settings.password_hashing)."""
        return registry.password_hashing(self.release_date)

    @property
    def user_required(self):
        """Whether the entry declares user_required, which the page enforces."""
        return any(rule.setting.name == "user_required" for rule in self.rules)

    def effect(self, setting):
        """What the setting does on the entry's family."""
        return getattr(setting, EFFECTS[self.init_format])

    def field(self, name):
        for field in self.fields:
            if field.name == name:
                return field
        raise KeyError(name)

    def group(self, name):
        return next((group for group in self.groups if group.name == name), None)

    def members(self, group):
        return tuple(field for field in self.fields if field.group == group.name)

    @property
    def names(self):
        """The names of the form's inputs."""
        return {name for field in self.fields for name in field.inputs} | {group.name for group in self.groups}


def _top(path):
    return path.partition(".")[0]


def build(offer, settings, facts, release_date):
    """The Form for an imager_settings.Offer, pre-filled from the device
    view's settings {devices.yaml field: value} and facts {fact: value};
    release_date is the manifest entry's."""
    fields, rules, not_offered, excluded, not_supported_yet = [], [], [], [], []
    offers = {}
    for setting_offer in offer.settings:
        setting = setting_offer.setting
        if setting.rollout_field:
            offers[setting.rollout_field] = setting_offer
        if setting_offer.state == registry.EXCLUDED:
            excluded.append(setting_offer)
        elif setting_offer.state == registry.NOT_SUPPORTED_YET:
            not_supported_yet.append(setting_offer)
        elif setting_offer.state != registry.OFFERED:
            not_offered.append(setting_offer)
        elif setting.field.kind == registry.NONE:
            rules.append(setting_offer)
        elif not setting.rollout_field:
            raise ValueError(f"the setting {setting.name} is offered, and has no rollout field")
        else:
            current = settings.get(setting.devices_field) if setting.secrecy == registry.SHOWN \
                else facts.get(setting.fact)
            group = _top(setting.rollout_field) if _top(setting.rollout_field) in MODE_GROUPS else ""
            fields.append(Field(setting, setting.rollout_field, current, setting_offer.choices, group))
    groups = []
    for name in MODE_GROUPS:
        members = [field for field in fields if field.group == name]
        if not members:
            continue
        required = tuple(field.name for field in members if field.name in netinstall_devices.REQUIRED_LEAVES)
        first = next(field for field in members if field.name == required[0])
        groups.append(Group(name, GROUP_LABELS.get(name, name), first.setting.default, required,
                            present=first.current is not None))
    return Form(
        init_format=offer.init_format, release_date=release_date, fields=tuple(fields), groups=tuple(groups),
        rules=tuple(rules), not_offered=tuple(not_offered), excluded=tuple(excluded),
        not_supported_yet=tuple(not_supported_yet),
        unsupported_capabilities=offer.unknown_capabilities() + offer.unported_capabilities(), offers=offers,
    )


def _refused(text):
    return Refused(HTTPStatus.BAD_REQUEST, text)


def _check(field, value):
    """The value as the device settings check it; Refused without it."""
    try:
        return netinstall_devices.VALUE_CHECKS[field.setting.devices_field](value)
    except netinstall_devices.Invalid as error:
        raise _refused(f"{field.setting.label}: {error.problem}") from None


def _text(field, raw):
    return raw if field.name in VERBATIM else raw.strip()


def _password(form, field, fields):
    """What a password field of the POST sets: _KEPT when the password and
    its confirmation are both empty, else the hash of the password, which
    both must give, as Imager's cryptPassword hashes it for the entry. The
    password is dropped here: only its hash is returned."""
    typed, confirmation = (fields.get(name) or "" for name in field.inputs)
    if not typed and not confirmation:
        return _KEPT
    if typed != confirmation:
        raise _refused(f"{field.setting.label}: the password and its confirmation differ; type the same password "
                       "in both, or leave both empty to keep the device's")
    try:
        hashed = imager_password.hash_password(typed, form.release_date)
    except imager_password.Invalid as error:
        raise _refused(f"{field.setting.label}: {error}") from None
    return _check(field, hashed)


def _value(field, raw):
    """What a field of the POST sets: _KEPT, or the value for the rollout."""
    if raw is None:
        return _KEPT
    kind = field.kind
    if kind == registry.BOOLEAN:
        if raw not in BOOLEAN_CHOICES:
            raise _refused(f"{field.setting.label}: choose keep, on or off")
        return _KEPT if raw == KEEP else raw == ON
    if kind == registry.CHOICE:
        if raw == KEEP:
            return _KEPT
        values = [choice.value for choice in field.choices]
        if raw not in values:
            raise _refused(f"{field.setting.label}: choose keep or one of {', '.join(values)} for this image")
        return raw
    if kind == registry.TEXT:
        text = _text(field, raw)
        current = field.current if isinstance(field.current, str) else ""
        if text == current:
            return _KEPT
        if not text:
            if field.clearable:
                return None
            raise _refused(f"{field.setting.label}: can't be empty; leave it as it is to keep the device's")
        checked = _check(field, text)
        return _KEPT if checked == field.current else checked
    if kind == registry.SECRET:
        return _KEPT if raw == "" else _check(field, raw)
    if kind == registry.KEYS:
        keys = [line.strip() for line in raw.splitlines() if line.strip()]
        return list(_check(field, keys)) if keys else _KEPT
    raise ValueError(f"the page has no field for the kind {kind} of {field.setting.name}")


def _refuse_unknown(form, names):
    """Refused for the first field of names that the form doesn't have: by
    its setting and why, or by their number, as a name may be a value."""
    for name in names:
        setting_offer = form.offers.get(name)
        if setting_offer is None:
            continue
        setting = setting_offer.setting
        if setting_offer.state == registry.EXCLUDED:
            why = f"not supported by pi-forge: {setting_offer.reason}"
        else:
            why = setting_offer.reason or "not offered"
        raise _refused(f"{setting.label}: this image of this release doesn't allow it on the page: {why}")
    raise _refused(f"the form has {len(names)} unknown field{'s' if len(names) > 1 else ''}")


def parse(form, fields, taken_hostnames=()):
    """{rollout field: value} of what a POST of the form sets, the kept
    fields left out; Refused (400) for a field the form doesn't have, or a
    value that is not valid. fields are the POST's {name: text}, without
    pi-forge's own (device, image, channel, ...). taken_hostnames are those
    of the other devices and their rollouts."""
    unknown = [name for name in fields if name not in form.names]
    if unknown:
        _refuse_unknown(form, unknown)
    settings = {}
    for field in form.fields:
        if field.group:
            continue
        if field.kind == registry.PASSWORD:
            value = _password(form, field, fields)
        else:
            value = _value(field, fields.get(field.name))
        if value is not _KEPT:
            settings[field.name] = value
    for group in form.groups:
        settings.update(_group(form, group, fields))
    if settings.get("hostname") in set(taken_hostnames) - {None}:
        raise _refused("Hostname: another device has it, in the device settings or its rollout")
    if form.user_required:
        _check_user_required(form, settings)
    return settings


def _check_user_required(form, settings):
    """Refused when the merged settings would have no user name or no
    password hash, as the server refuses them at arm and at handout
    (netinstall_devices.release_problems): the device's count when the
    device view has the name and says a password is set."""
    if not settings.get(USER_NAME, _current(form, USER_NAME)):
        raise _refused(f"{registry.SETTINGS['user_name'].label}: missing. {USER_REQUIRED}")
    device_password = _current(form, PASSWORD)
    if PASSWORD not in settings and device_password is not True:
        why = "the device has none" if device_password is False else "the device view doesn't say whether it has one"
        raise _refused(f"{registry.SETTINGS['password'].label}: missing, as {why}; type one, twice. {USER_REQUIRED}")


def logged(settings):
    """What the log says of the settings a POST sets: their names, and
    "password": true for a login password instead of its field, never a
    value."""
    passwords = {name for name in settings
                 if netinstall_devices.ROLLOUT_SETTINGS[name].field.kind == registry.PASSWORD}
    return {"settings": sorted(set(settings) - passwords), **({"password": True} if passwords else {})}


def _group(form, group, fields):
    """What a POST sets of a mode group: nothing (keep), its first required
    field null (none), or what set gives."""
    mode = fields.get(group.name, KEEP)
    if mode not in MODE_CHOICES:
        raise _refused(f"{group.label}: choose keep, set or none")
    members = form.members(group)
    values = {field.name: _value(field, fields.get(field.name)) for field in members}
    changed = [field for field in members if values[field.name] is not _KEPT]
    if mode != SET:
        if changed:
            raise _refused(f"{group.label}: choose set to change {changed[0].setting.label}")
        return {} if mode == KEEP else {group.required[0]: None}
    given = {}
    for field in members:
        if field.name in group.required:
            text = _text(field, fields.get(field.name) or "")
            if not text:
                raise _refused(f"{field.setting.label}: missing; give it, or keep the device's {group.label}")
            given[field.name] = _check(field, text)
        elif values[field.name] is not _KEPT:
            given[field.name] = values[field.name]
    if group.name == "wifi":
        _check_network(form, given)
    return given


def _current(form, name):
    try:
        return form.field(name).current
    except KeyError:
        return None


def _check_network(form, given):
    """The rules of a Wi-Fi network that the page can check, as
    merge_rollout applies them: the device's passphrase, hidden and
    WPA3-only stay only for its own network, and an open network is an
    explicit choice."""
    same_network = given["wifi.ssid"] == _current(form, "wifi.ssid")
    passphrase = given.get("wifi.password")
    open_network = given.get("wifi.open")
    keeps_passphrase = same_network and _current(form, "wifi.password") is True
    stays_open = same_network and _current(form, "wifi.open") is True and open_network is None
    if passphrase and open_network is True:
        raise _refused("Wi-Fi passphrase: an open network has none; leave it empty, or don't choose an open network")
    if not passphrase and open_network is not True and not keeps_passphrase and not stays_open:
        raise _refused("Wi-Fi passphrase: missing; give the network's passphrase, or choose an open network")
    if not passphrase and open_network is not True:
        # The device's passphrase stays: the server checks it.
        return

    def effective(name):
        if name in given:
            return given[name]
        return _current(form, name) is True if same_network else False

    network = {"ssid": given["wifi.ssid"], "country": given["wifi.country"],
               "hidden": effective("wifi.hidden"), "wpa3_only": effective("wifi.wpa3_only")}
    network.update({"password": passphrase} if passphrase else {"open": True})
    try:
        netinstall_devices.CHECKS["wifi"](network)
    except netinstall_devices.Invalid as error:
        setting = netinstall_devices.ROLLOUT_SETTINGS.get(error.path)
        raise _refused(f"{setting.label if setting else 'Wi-Fi'}: {error.problem}") from None


def nest(settings):
    """The rollout's fields of {rollout field: value}, nested as in
    devices.yaml: {"wifi.ssid": "x"} is {"wifi": {"ssid": "x"}}."""
    nested = {}
    for path, value in settings.items():
        top, _, leaf = path.partition(".")
        if leaf:
            nested.setdefault(top, {})[leaf] = value
        else:
            nested[top] = value
    return nested


# ------------------------------------------------------------ following one

NOT_VALID = "not valid"
REMOVED_WITH_THIS_ROLLOUT = "none (removed with this rollout)"


def _shown(setting, value):
    kind = setting.field.kind
    if kind == registry.BOOLEAN:
        if value is True:
            return "on"
        # false and null both turn it off (merge_rollout).
        return "off" if value is False or value is None else NOT_VALID
    if kind == registry.CHOICE:
        labels = {choice.value: choice.imager for choice in setting.field.choices}
        return labels[setting.field.choices[0].value] if value is None else labels.get(value, NOT_VALID)
    if value is None:
        return setting.default
    return value if isinstance(value, str) else NOT_VALID


def _described(setting, value):
    if setting.secrecy == registry.WRITE_ONLY:
        return SET_WITH_THIS_ROLLOUT if value is not None else "none"
    if setting.field.kind == registry.KEYS:
        try:
            keys = netinstall_devices.VALUE_CHECKS[setting.devices_field](value)
        except netinstall_devices.Invalid:
            return f"{SET_WITH_THIS_ROLLOUT} ({NOT_VALID})"
        return ", ".join(netinstall_devices.ssh_key_fingerprint(key) for key in keys)
    return _shown(setting, value)


def describe(values):
    """((label, text), ...) of the settings a rollout's values set, in the
    registry's order: the value of a shown setting, "set with this rollout"
    for a passphrase or a password, and the fingerprints of SSH keys. A
    group the rollout removes, as the form's "none" writes it (wifi:
    {ssid: null}) or as null, is one row that says so, not the default of
    its first field. It never holds a value that is not shown."""
    if not isinstance(values, dict):
        return ()
    described = []
    for top, leaves in netinstall_devices.ROLLOUT_TOPS.items():
        if top in netinstall_devices.ROLLOUT_REQUIRED_FIELDS or top not in values:
            continue
        value = values[top]
        if top in MODE_GROUPS and (value is None or isinstance(value, dict) and leaves[0] in value
                                   and value[leaves[0]] is None):
            described.append((GROUP_LABELS.get(top, top), REMOVED_WITH_THIS_ROLLOUT))
            continue
        if not leaves:
            given = {top: value}
        elif value is None:
            # The whole mapping off: as its first field null.
            given = {f"{top}.{leaves[0]}": None}
        elif isinstance(value, dict):
            given = {f"{top}.{leaf}": value[leaf] for leaf in leaves if leaf in value}
        else:
            described.append((top, NOT_VALID))
            continue
        for path, leaf_value in given.items():
            setting = netinstall_devices.ROLLOUT_SETTINGS[path]
            described.append((setting.label, _described(setting, leaf_value)))
    return tuple(described)
