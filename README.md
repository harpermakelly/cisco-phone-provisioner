# Cisco 79xx phone provisioner

A small web page that writes the config files for Cisco 79xx desk phones, so they work with FreePBX or
another Asterisk system. Fill in a form for each phone instead of editing `SEP<MAC>.cnf.xml` by hand.

> **No warranty and no support.** This was built for one home setup and is shared as is, in case it is useful
> to someone else. Use it at your own risk. Questions and issues may go unanswered.

![The Phones page](docs/phones.png)

## Overview

- **One form per phone:** name, lines, speed dials, ring behavior and firmware. Settings shared by all phones
  are in one place.
- **Its own TFTP server:** phones that ask for a config show up in the list by themselves, and you can see when
  each one last loaded its file.
- **Extras:** phone book, wallpapers, ringtones, a shared background and ringtone, a restart button, and a
  way to take the Do Not Disturb button off a phone.
- **Import:** reads existing `SEP*.cnf.xml` files. Replaced files are kept as backups.
- **Updates in the browser:** signed packages, with a way back to the version from before.

It is plain Python with no packages to install.

**Tested on** the 7942G with SIP firmware 9.4(2)SR3 and FreePBX 17 (PJSIP). The form also offers the 7906, 7911,
7941, 7945, 7961, 7962, 7965, 7970, 7971 and 7975, but those have not been tried on real phones.

## Setup

The examples use `192.0.2.10` for the PBX and `100` for an extension. Replace them with your own.

### What you need

- FreePBX or Asterisk, and phones that can reach it. A separate voice network (VLAN) is a good idea, because
  phones load their config, SIP secret included, over unencrypted TFTP.
- The Cisco **SIP** firmware for your model, from [software.cisco.com](https://software.cisco.com/download/home)
  (needs a Cisco login). For the 7942 and 7962 that is `cmterm-7942_7962-sip.9-4-2SR3-1.zip`. It isn't included
  here because it is Cisco's.
- A Linux machine with Python 3.11 or newer. It can be the PBX itself.

### 1. Install

**On the PBX or another Linux machine.** Avoid Docker on a FreePBX machine, as it rewrites the firewall rules.
Download `phoneprov-VERSION.zip` from the
[latest release](https://github.com/harpermakelly/cisco-phone-provisioner/releases/latest). Then, as root:

    unzip phoneprov-*.zip -d /opt
    (umask 077; echo 'UI_PASSWORD=pick-a-password' > /opt/phoneprov/.env)
    mkdir -p /tftpboot
    cp /opt/phoneprov/phoneprov.service /etc/systemd/system/
    systemctl disable --now tftpd-hpa    # only if another TFTP server is installed
    systemctl daemon-reload
    systemctl enable --now phoneprov

**Or with Docker, on a separate Linux machine:**

    git clone https://github.com/harpermakelly/cisco-phone-provisioner.git phoneprov && cd phoneprov
    (umask 077; echo 'UI_PASSWORD=pick-a-password' > .env)
    docker compose up -d --build

Docker Desktop on Mac or Windows won't work, because TFTP needs real host networking.

Open `http://192.0.2.10:8042`. Log in with that password. If you use the FreePBX firewall,
it must trust the network you browse from and the phones' network.

### 2. Fill in Settings

Set the PBX address, time server and time zone under **Settings**. If the app is not on the PBX, also set
**This app's address** under Phone defaults. Upload the Cisco zip under **Firmware**.

### 3. Point the phones at it

In the DHCP settings of the phones' network, set **option 150** to the address of the machine running this app.
Set option 66 to the same address if your router has a field for it.

### 4. Add the extension in FreePBX

1. Add a SIP (chan_pjsip) extension.
2. Shorten its secret to 12 or fewer letters and digits.
3. On the Advanced tab, set **Force rport** and **Rewrite Contact** to **No**.
4. Submit, then Apply Config.

### 5. Add the phone

![The form for one phone](docs/phone-form.png)

1. Plug the phone in. It appears under "Found, not set up". You can also press **Add phone** and type the MAC
   address from the sticker on its back.
2. Enter the extension and the same secret, and save.
3. Unplug the phone and plug it back in. If it still runs other firmware, it says "Upgrading" and restarts by
   itself. Leave it alone for 10 minutes.

To reset a phone completely, hold `#` while plugging it in until the line buttons flash, then type `123456789*0#`.
It loads its firmware again afterwards, so upload that first.

### Updating

Wait until no phone is loading firmware, then update the way you installed:

- **Release zip:** download the newer zip and upload it, still zipped, under **Versions and updates**. If the new
  version doesn't start, the old one comes back by itself.
- **Docker or another git clone:** run `git pull` in the folder, then `docker compose up -d --build` (or
  `systemctl restart phoneprov` without Docker).

Release zips are signed. An install accepts uploads only if they are signed with the key it already has, in
`release-key.pub`. A release zip brings the key for this project's releases. A git clone has no key, so its
versions page refuses uploads.

An upload replaces the app, but not the small part that installs and switches versions. If the release notes ask for
it, renew that part too, as root: `unzip -o phoneprov-VERSION.zip -d /opt && systemctl restart phoneprov`. Phones and
settings are kept.

### Building your own packages

If you change the code, build and sign the package with your own key:

    tools/build.sh

1. The first run makes a private key in `~/.config/phoneprov/release-key.pem`. **Keep it private and never
   commit it.** Anyone who has it can make packages your install accepts.
2. Install the first package by hand, as root. The app then trusts your key instead of the one it had:
   `unzip -o phoneprov-VERSION.zip -d /opt && systemctl restart phoneprov`
3. For later versions, raise `VERSION` in `app/__init__.py`, put a new first paragraph in `CHANGES`, run
   `tools/build.sh` again, and upload the zip under **Versions and updates**.

### Options

These go in `.env`:

| Name | Default | Use |
| --- | --- | --- |
| `UI_PASSWORD` | none | Password for the page. Without it or `AUTH_PROXY`, nobody can open the page. |
| `AUTH_PROXY` | none | Address of an HTTPS proxy that checks logins. Replaces the password (see below). |
| `LOGOUT_URL` | none | Where **Log out** goes when `AUTH_PROXY` is set |
| `UI_PORT` | `8042` | Port of the page |
| `UI_BIND` | all | Address the page listens on |
| `TRUSTED_PROXY` | none | Address of an HTTPS proxy that doesn't check logins (see below) |
| `TFTP_BIND` | all | Set this to the phones' side if the machine has several addresses |
| `TFTP_ENABLED` | `true` | `false` if you use another TFTP server |

The page uses plain HTTP. Keep it on a network you trust and never open it to the internet.

### HTTPS with a proxy

The page can sit behind a proxy such as Caddy. Give it a host name of its own, not a folder under another site:

    phones.example.com {
        reverse_proxy 192.0.2.10:8042
    }

Leave port 8042 reachable for the phones, which keep using plain HTTP without a login. FreePBX already uses ports 80
and 443 on its own machine, so run the proxy somewhere else. Put its address in `TRUSTED_PROXY`, so that wrong
passwords are counted for each visitor and not for the proxy as a whole.

### Logging in with Authelia

[Authelia](https://www.authelia.com) or a similar login service can replace the password. With Caddy:

    phones.example.com {
        route {
            request_header -Remote-User
            forward_auth authelia:9091 {
                uri /api/authz/forward-auth
                copy_headers Remote-User
            }
            reverse_proxy 192.0.2.10:8042
        }
    }

Then put this in `.env`, remove `UI_PASSWORD`, and restart the service:

    AUTH_PROXY=192.0.2.20
    LOGOUT_URL=https://auth.example.com/logout?rd=https://phones.example.com/

- `AUTH_PROXY` is the address the proxy's connections come from, or several with commas. Host names and networks are
  not accepted. Logging in works only from that address and with one `Remote-User` header, so sending that header straight
  to port 8042 doesn't help anyone. Everyone else gets a page that says so, with the address they came from.
- The address after `rd=` is this page's own. Without it, someone who logs out and in again stays on Authelia's page.
- **Only set it for a proxy that checks logins on every path of this site.** Whoever the proxy names is let in, so
  decide in Authelia who may open it. Other traffic must not leave the proxy's machine with the same address, for
  example through NAT or a VPN.
- Use Caddy 2.11.4 or later. Some older versions could pass on a `Remote-User` that the visitor made up. The
  `request_header` line removes it in any case. It has to come first, which is what `route` is for.
- If the login service is down, the phones keep working. To get in, remove `AUTH_PROXY`, set `UI_PASSWORD` and restart.

## Troubleshooting

Start with the **Activity** page, which lists every file the phones ask for, and
`journalctl -u phoneprov`, which also shows what the phones answer.

| Problem | Likely cause and fix |
| --- | --- |
| Nothing in Activity | The phone isn't reaching the app. Check option 150, that UDP port 69 is open, and that no other TFTP server is running. |
| "Not found" for CTL, ITL or language files | Normal. The phone works without them. |
| "Error verifying config info" or "Unprovisioned" | The phone rejected its whole config. On a 7942, the phone's name can have 11 characters at most, and labels, caller names and secrets 30. |
| Stuck on "Upgrading" | A firmware file is missing (see the Firmware page), or the phone was restarted during the download. Give it 10 minutes before you unplug it. |
| Loads its config but doesn't register | Set Force rport and Rewrite Contact to No, shorten the secret to 12 characters, and press Apply Config. |
| Worked, then can't call or be called | Often fail2ban. These phones send a message Asterisk logs as a failed login ("No matching endpoint found"). Check with `fail2ban-client status asterisk-iptables`, then see below. |
| Background or ringtone is refused | Restart the phone once so it loads its newest config. Its web page must be on, under Passwords and access. |
| The password manager offers the PBX's login | Both pages have the same address. Let it match the port too. In Bitwarden, set the login's match detection to **Host**. |
| "This page opens only through its HTTPS address" | You opened port 8042 directly, or `AUTH_PROXY` isn't the address the proxy connects from. The page shows the address it saw. |
| Restart button does nothing | The app presses the phone's own keys (Settings, then `**#**`) through its web page, so that must be on. A settings menu password may block it. |
| Rings once about a minute after starting | The phone probably plays the shared ringtone when it first receives it. It doesn't happen on every restart. |
| Do Not Disturb silences a phone that must ring | Set Do Not Disturb to Always off in the phone's form, and restart the phone. FreePBX's own DND codes (`*76`, `*78`) are separate. |
| The clock is off by an hour | Pick the zone that matches your daylight saving rules in Settings, and restart the phones. |

**Keeping fail2ban away from the phones.** Create `/etc/fail2ban/jail.d/zz-local-networks.local` with your phones'
network in it. This only stops fail2ban from blocking that network, so use it for networks you trust:

    [DEFAULT]
    ignoreip = 127.0.0.1/8 192.0.2.0/24

    [asterisk-iptables]
    ignoreip = 127.0.0.1/8 192.0.2.0/24

Then run `systemctl restart fail2ban`, and `fail2ban-client set asterisk-iptables unbanip 192.0.2.50` for a phone
that is already blocked.

## Development

Run the tests with `python3 -m unittest tests.test_app`. They need `bash` and `openssl`.

| File | What it does |
| --- | --- |
| `app/launcher.py` | Holds the web port, starts the app, and installs and switches versions |
| `app/server.py` | The web page's API, and what phones fetch over HTTP |
| `app/phoneconfig.py` | Builds, reads and checks the phones' files |
| `app/store.py` | Saved settings and phones |
| `app/push.py` | Sends commands to a phone: background, ringtone, restart |
| `app/tftp.py` | The TFTP server |

The notes on [usecallmanager.nz](https://usecallmanager.nz/) were a great help with the file formats. Cisco is a
trademark of Cisco Systems, Inc. This project is not affiliated with Cisco.

## License

Copyright (C) 2026 Harper Kelly. Licensed under [GPL-3.0](LICENSE). You may use, change and share
this, also commercially. If you pass on a copy, changed or not, you have to include its source code under the same license.
