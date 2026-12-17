# NEXUS LAB Host App — Installation Guide

This guide is for people installing the **standalone NEXUS LAB Host App** on Linux or Windows. It covers download verification, installation, first launch, guest connection, upgrades and removal.

The Host App is installed only on the computer that hosts a room. Guests join through a browser and do not install the Host App.

> **Choose the correct 64-bit x86_64 build.** Linux users need the Linux package; Windows users need the Windows package. There is currently no native macOS package. Do not download GitHub's **Source code** archive.

The standalone package includes the application runtime and its dependencies. You do not need to install Python, pip, Tkinter/Tcl or OpenSSL.

## 1. Download and verify the package

1. Open the [NEXUS LAB Host App repository](https://github.com/kzlca/nexus-lab-host).
2. In the README's **Download NEXUS LAB Host** section, click the download for your operating system:
   - [Download Linux x86_64](https://github.com/kzlca/nexus-lab-host/actions/runs/49963021082/artifacts/17074661865)
   - [Download Windows x86_64](https://github.com/kzlca/nexus-lab-host/actions/runs/49964797589/artifacts/17075588890)
3. Your download is a GitHub artifact ZIP. Extract that ZIP first. Inside it are the actual Host App ZIP and the matching checksum file.
4. Verify the **inner Host App ZIP** using the checksum file before extracting or installing it.

These are temporary preview downloads and currently expire on **January 16, 2027**. The download links will be replaced by permanent GitHub Release assets after final acceptance testing.

### Verify on Linux

Open a terminal in the folder containing the inner Host App ZIP and `SHA256SUMS-linux.txt`, then run:

```bash
sha256sum -c SHA256SUMS-linux.txt
```

The result should say `NEXUS-LAB-Host-linux-x86_64.zip: OK`. Do not install the package if verification fails.

### Verify on Windows

Open PowerShell in the folder containing the inner Host App ZIP and `SHA256SUMS-windows.txt`, then run:

```powershell
(Get-FileHash .\NEXUS-LAB-Host-windows-x86_64.zip -Algorithm SHA256).Hash
Get-Content .\SHA256SUMS-windows.txt
```

Compare the 64-character hash printed by the first command with the hash in the checksum file. They must match exactly. Do not install the package if they do not match.

## 2. Install on Linux

1. In your file manager, right-click `NEXUS-LAB-Host-linux-x86_64.zip` and choose **Extract Here** or **Extract to…**.
2. Open the extracted `NEXUS-LAB-Host` folder. You should see folders such as `runtime` and `scripts`, plus `README-HOST.txt`.
3. Open a terminal **inside this extracted folder**. Run:

   ```bash
   bash scripts/install_nexus_host_linux.sh
   ```

4. Wait for the message that the application was installed.
5. Open your desktop's application launcher/menu and search for **NEXUS LAB Host**.

The installer copies the app to:

```text
~/.local/opt/nexus-lab-host
```

It creates an application-menu entry for your user. It does not need `sudo` or administrator access. You can delete the extracted download folder after installation; the installed application is a separate copy.

**If the application-menu entry does not appear:** log out and back in, or start it from a terminal with:

```bash
~/.local/opt/nexus-lab-host/scripts/start_nexus_host_linux.sh
```

## 3. Install on Windows

1. In File Explorer, right-click `NEXUS-LAB-Host-windows-x86_64.zip` and choose **Extract All…**.
2. Open the extracted `NEXUS-LAB-Host` folder, then open its `scripts` folder.
3. Double-click `install_nexus_host_windows.bat`. Allow it to finish; its window will report whether installation succeeded.
4. Open the Windows **Start** menu and search for **NEXUS LAB Host**.

The installer copies the application to:

```text
%LOCALAPPDATA%\Programs\NEXUS LAB Host
```

It creates a Start Menu shortcut for your Windows user. It normally does not require administrator access, and you do not need to install Python. You can delete the extracted download folder after installation.

When Windows Firewall asks about network access, allow NEXUS LAB Host on **Private networks only**. Do not allow it on Public networks.

## 4. First launch: start the room on the host computer

1. Launch **NEXUS LAB Host** from the application menu (Linux) or Start menu (Windows).
2. Check the **Game Website** field. For the published NEXUS LAB game, the default should be:

   `https://kzlca.github.io/nexus-lab/`

   Leave this address as-is when using the public website.
3. Click **Start Hosting**.
4. Wait until the Host App reports **READY**. Keep the Host App open for as long as the room is in use.
5. Note the host's private LAN IPv4 address, the **Certificate Setup URL**, and the displayed **SHA-256 fingerprint**. Share the setup URL and host address with the intended guests. Confirm the fingerprint with them through a separate trusted channel.

The host firewall must allow inbound TCP connections on port **8000** (certificate setup) and **8787** (room coordinator) on the trusted private network. The app may cause the operating system to show a firewall permission prompt. Allow Private-network access only.

**Network safety:** NEXUS LAB Host is designed for a trusted local network or a private VPN. Anyone who can reach the host on that network may be able to join; this is not invitation-based public matchmaking. Do not use an untrusted public Wi-Fi network, do not enable Public-network firewall access, and do not configure router port forwarding. Ports **8788** and **8790** are loopback-only.

## 5. Connect another computer or device as a guest

The guest does not install NEXUS LAB Host. The guest uses a web browser and the public game.

1. Connect the guest device to the same trusted LAN as the host, or to a private VPN that can reach the host.
2. Open the **Certificate Setup URL** supplied by the host.
3. Before trusting anything, compare the page's SHA-256 fingerprint with the fingerprint shown in the Host App. They must match exactly. Ask the host to confirm the fingerprint through a separate channel.
4. Download and install only the **public root CA certificate** from the setup page into the device's trusted root certificate store. Never ask for, copy or install the CA private key. Restart the browser after installing the certificate.
5. Firefox may use its own certificate store. In Firefox, open **Settings → Privacy & Security → Certificates → View Certificates → Authorities**, import the public CA certificate, enable website identification trust, and restart Firefox.
6. Open the game: <https://kzlca.github.io/nexus-lab/play/>.
7. Choose **Join Host**, enter the host computer's private IPv4 address (for example, `192.168.1.25`), and approve the browser's Local Network Access prompt if it appears.
8. Once connected, choose a workstation. Screen sharing uses the browser's normal screen picker; the person sharing must explicitly select and approve the screen or window.

Only trust a CA from a host you control on a network you trust. Always compare the fingerprint; do not trust a certificate based only on its name or appearance.

## 6. Upgrade to a newer version

Stop hosting and close the Host App before upgrading. Download and verify the new ZIP, then extract it.

For a clean upgrade, keep the current application folder as a temporary backup, then run the new installer:

- **Linux:** rename `~/.local/opt/nexus-lab-host` to `~/.local/opt/nexus-lab-host.previous`, then run `bash scripts/install_nexus_host_linux.sh` from the newly extracted package.
- **Windows:** rename `%LOCALAPPDATA%\Programs\NEXUS LAB Host` to `NEXUS LAB Host.previous`, then run the new `scripts\install_nexus_host_windows.bat`.

The application installs into the normal location again. Keep the old application folder until the new version has launched and successfully reached **READY**. The user data directories below are separate and should not be renamed or deleted during an upgrade.

## 7. Uninstall the application

First stop hosting and close the app. Removing the application does **not** require removing your personal settings or TLS identity.

- **Linux:** remove `~/.local/opt/nexus-lab-host` and the menu entry `${XDG_DATA_HOME:-$HOME/.local/share}/applications/nexus-lab-host.desktop`.
- **Windows:** remove the folder `%LOCALAPPDATA%\Programs\NEXUS LAB Host` and the shortcut `%APPDATA%\Microsoft\Windows\Start Menu\Programs\NEXUS LAB Host.lnk`.

### Personal data is separate

The app keeps its settings, database/state, logs and TLS credentials outside the installation folder. Keep these directories when upgrading or when you might reinstall:

| Operating system | User data location |
|---|---|
| Linux — application data | `~/.local/share/nexus-lab/host-app` |
| Linux — configuration and TLS identity | `~/.config/nexus-lab/host-app` |
| Linux — state and logs | `~/.local/state/nexus-lab/host-app` |
| Windows — local data and state | `%LOCALAPPDATA%\NEXUS LAB\Host App` |
| Windows — configuration | `%APPDATA%\NEXUS LAB\Host App` |

Do not delete these folders unless you intentionally want to remove the host's saved data and certificate identity. Back them up first. Removing the host's private CA identity means guests may need to trust a newly generated certificate after a future reinstall.

## Troubleshooting

- **The installer script cannot be found:** extract the ZIP first. Run the installer from inside the extracted `NEXUS-LAB-Host` folder; do not try to run it from inside the ZIP preview.
- **The app does not appear in the menu:** log out and in again, or use the Linux launch command above. On Windows, search the Start menu for its exact name.
- **The app does not reach READY:** confirm the host is on a private LAN, ports 8000 and 8787 are available, and the firewall permits those ports on the private network. Stop any previous Host App instance cleanly.
- **A guest cannot connect:** confirm both devices can reach each other on the LAN/VPN, check the host's private IPv4 address and firewall, approve Local Network Access, and make sure the guest has trusted the correct CA certificate after matching the fingerprint.
- **The browser reports a certificate error:** reopen the current host's Certificate Setup URL, compare fingerprints again, install that host's public CA certificate, and fully restart the browser. Do not reuse a certificate from an unrelated host.
- **No screen is shared:** the connected participant must approve the browser's screen picker.

For additional architecture and developer information, see [the standalone packaging notes](NEXUS-LAB-HOST-APP-STANDALONE-PACKAGING.md).
