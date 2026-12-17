<div align="center">

# NEXUS LAB Host

**Host a private NEXUS LAB room on your own computer.**

A lightweight desktop host for the browser-based shared 3D workspace. Install the Host App on one computer; everyone else joins through a web browser.

<a href="https://kzlca.github.io/nexus-lab/play/"><img src="https://img.shields.io/badge/PLAY_NOW-OPEN_NEXUS_LAB-58BCE9?style=for-the-badge&logo=googlechrome&logoColor=06121b" alt="Play NEXUS LAB" width="310"></a>
<a href="docs/INSTALLING-NEXUS-LAB-HOST.md"><img src="https://img.shields.io/badge/READ-INSTALL_GUIDE-26394D?style=for-the-badge&logo=readthedocs&logoColor=white" alt="Read the installation guide" width="270"></a>

</div>

---

## Download NEXUS LAB Host

Choose the package for the computer that will host the room. These are **64-bit x86_64** builds.

<div align="center">

<a href="https://github.com/kzlca/nexus-lab-host/actions/runs/49963021082/artifacts/17074661865"><img src="https://img.shields.io/badge/DOWNLOAD-LINUX%20x86__64-2E8B57?style=for-the-badge&logo=linux&logoColor=white" alt="Download NEXUS LAB Host for Linux 64-bit" width="300"></a>
&nbsp;&nbsp;
<a href="https://github.com/kzlca/nexus-lab-host/actions/runs/49964797589/artifacts/17075588890"><img src="https://img.shields.io/badge/DOWNLOAD-WINDOWS%20x86__64-2878C8?style=for-the-badge&logo=windows&logoColor=white" alt="Download NEXUS LAB Host for Windows 64-bit" width="300"></a>

</div>

| Platform | Package | Installation |
|---|---|---|
| Linux 64-bit | `NEXUS-LAB-Host-linux-x86_64.zip` | Extract, then run `bash scripts/install_nexus_host_linux.sh` |
| Windows 64-bit | `NEXUS-LAB-Host-windows-x86_64.zip` | Extract, open `scripts`, then run `install_nexus_host_windows.bat` |
| macOS | Not available | No native macOS build is currently published. |

**About these downloads:** The buttons currently open the successful GitHub Actions build artifacts. Download the artifact ZIP and extract it first; inside it you will find the actual Host App ZIP and its `SHA256SUMS` file. Verify the inner application ZIP before extracting and installing it. These are temporary preview downloads and expire on **January 16, 2027**. Permanent release downloads will replace them after acceptance testing.

## Quick install

<details open>
<summary><strong>Linux</strong></summary>

1. Download the Linux build above.
2. Extract the downloaded GitHub artifact ZIP.
3. Inside the extracted folder, extract `NEXUS-LAB-Host-linux-x86_64.zip`.
4. Verify the application ZIP using the included `SHA256SUMS-linux.txt` file:

   ```bash
   sha256sum -c SHA256SUMS-linux.txt
   ```

5. Open a terminal in the extracted `NEXUS-LAB-Host` folder and run:

   ```bash
   bash scripts/install_nexus_host_linux.sh
   ```

6. Launch **NEXUS LAB Host** from your desktop application menu.

No `sudo`, Python, pip, Tkinter or OpenSSL installation is required.

</details>

<details open>
<summary><strong>Windows</strong></summary>

1. Download the Windows build above.
2. Extract the downloaded GitHub artifact ZIP.
3. Inside the extracted folder, extract `NEXUS-LAB-Host-windows-x86_64.zip`.
4. Verify the application ZIP using the included `SHA256SUMS-windows.txt` file. In PowerShell, compare the result of:

   ```powershell
   (Get-FileHash .\NEXUS-LAB-Host-windows-x86_64.zip -Algorithm SHA256).Hash
   ```

   with the hash in `SHA256SUMS-windows.txt`.

5. Open the extracted `NEXUS-LAB-Host\scripts` folder and double-click `install_nexus_host_windows.bat`.
6. Launch **NEXUS LAB Host** from the Windows Start menu.
7. When Windows Firewall asks, allow access on **Private networks only**.

No Python installation is required.

</details>

[**Open the complete installation guide →**](docs/INSTALLING-NEXUS-LAB-HOST.md) — includes step-by-step instructions for first launch, guest certificate setup, upgrades, safe uninstall and troubleshooting.

## How it works

- **One host computer:** runs the Host App and coordinates the private room.
- **Everyone else:** opens the browser game and joins the host's private LAN address. Guests do not install the Host App.
- **The game stays on the web:** the browser client is served from [NEXUS LAB on GitHub Pages](https://kzlca.github.io/nexus-lab/play/). The Host App does not bundle another copy of the game.
- **Screen sharing:** participants choose what to share through the browser's normal screen-sharing picker.

## Start a room

1. Install and open **NEXUS LAB Host** on the host computer.
2. Confirm the game website is `https://kzlca.github.io/nexus-lab/`.
3. Click **Start Hosting** and wait for **READY**.
4. Share the displayed Certificate Setup URL and the host's private IPv4 address with guests.
5. Keep the Host App running while the room is active. Stop hosting before closing it.

## Join a room

1. Connect to the same trusted local network as the host, or to a private VPN that can reach it.
2. Open the Certificate Setup URL supplied by the host.
3. Compare the page's SHA-256 fingerprint with the fingerprint shown in the Host App. They must match exactly.
4. Install only the **public root CA certificate** from that page as a trusted root, then restart the browser. Firefox may require importing it separately under **Settings → Privacy & Security → Certificates → View Certificates → Authorities**.
5. Open [NEXUS LAB](https://kzlca.github.io/nexus-lab/play/), choose **Join Host**, and enter the host's private IPv4 address.
6. Approve the browser's Local Network Access prompt, if shown, then join a workstation.

Never request, copy or install the host's CA private key. Only trust a certificate from a host you control, and always verify its fingerprint through a separate trusted channel.

## Network and privacy

NEXUS LAB Host is designed for a trusted LAN or private VPN — **not public matchmaking**.

- Allow inbound TCP **8000** (certificate setup) and **8787** (room coordinator) on the host's private-network firewall.
- TCP **8788** and **8790** are loopback-only.
- Do not enable public-network firewall access and do not configure router port forwarding.
- The host computer must remain on and the Host App must remain running during the session.

The Host App keeps its configuration, room state and TLS identity in the current user's application-data directories. These are separate from the installed program and should not be deleted during upgrades. See the [installation guide](docs/INSTALLING-NEXUS-LAB-HOST.md) for their locations and backup guidance.

---

<div align="center">

**Ready to explore?**

<a href="https://kzlca.github.io/nexus-lab/play/"><img src="https://img.shields.io/badge/PLAY_NOW-OPEN_THE_WORKSPACE-58BCE9?style=for-the-badge" alt="Play NEXUS LAB" width="320"></a>
<a href="docs/INSTALLING-NEXUS-LAB-HOST.md"><img src="https://img.shields.io/badge/HOST_A_ROOM-DOWNLOAD_THE_APP-26394D?style=for-the-badge" alt="Install the NEXUS LAB Host App" width="300"></a>

</div>
