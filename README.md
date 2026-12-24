# LanDrop

LanDrop is a direct file-transfer app for Windows and Android. Share files and folders on your local network without a cloud account, SMB shares, or a server. The Windows client uses Rust, Tauri, and Svelte. The native Android client uses Kotlin and Jetpack Compose Material 3.

Download the Windows installer or the Android APK from [GitHub Releases](https://github.com/Taikutsu-Lyrz/LanDrop/releases). The Android release supports Android 8.0 or later on ARM64 and x86-64 devices. The AAB is the Play Store upload artifact.

## Android

### Send and receive

1. Open **Send**, choose files or a folder, and select the receiving device. Use manual IP when discovery is unavailable. LanDrop streams files from the selected storage provider and keeps the relative folder paths.
2. To receive with LanDrop, open **Receive**, turn on receiving, and choose a save folder. On Android 10 or later, **Downloads/LanDrop** saves to the public Downloads area. You can also use the system picker to choose another folder. Received files are organized by category, and LanDrop remembers the chosen destination.
3. Review the transfer offer before accepting. **Quick Save** can prompt for each offer, auto-save from trusted devices with **Favorites**, or auto-save from any device with **On**. Pair-code protection is available in Settings.

The transfer screens show progress and speed and expose pause, resume, and cancel. Receive history keeps recent completed downloads. **Settings > Wi-Fi Direct** can host or scan a QR code for a direct connection between supported devices.

### Language and appearance

- **Settings > Theme and language** offers English, Dari, Japanese, Spanish, Turkish, and Portuguese, or follows the system language. Dari uses a right-to-left layout. Unsupported system languages fall back to English.
- Choose **System default**, **Light**, **Dark**, or **OLED** appearance. The first-run setup also offers the theme, language, and save folder.
- In **Settings > Preferences**, turn on sections to show their controls directly on the main Settings page. Drag sections or use **Move up** and **Move down** to reorder them. **Reset layout** restores the default arrangement. Appearance, language, and layout choices are remembered.

### Use Quick Share on Android

Select one or more files and tap **Share with Quick Share**, then choose **Quick Share** in Android's share menu. Android handles the transfer and any incoming Quick Share offers. Files received through Android's Quick Share can be selected again with LanDrop's system file picker.

## Windows

- On first launch, choose a theme, display language, and receive folder. Saved profiles keep their existing settings.
- Open **Settings > Theme and language** to follow the Windows display language or choose English, Dari, Japanese, Spanish, Turkish, or Portuguese. Dari uses a right-to-left layout. **Settings > Preferences** lets you pin and reorder Settings sections.
- In **Receive**, choose **Downloads/LanDrop**, pick another folder, or ask before saving. The setting applies to LanDrop and LocalSend. Quick Share uses **Downloads/LanDrop Quick Share**.
- The **Send** and **Receive** tabs show separate histories with up to 20 recent transfers each.

## Experimental Quick Share on Windows

LanDrop for Windows and the WinLook pill can exchange files with Android's
built-in Quick Share menu. The prototype uses a separate Python environment
with MultiDrop's Quick Share backend. A Windows installer with a bundled
runtime works without a separate Python installation. For builds without
the runtime, set it up from PowerShell with Python 3.11 or newer and Git installed.

```powershell
$quickShareEnv = Join-Path $env:LOCALAPPDATA 'LanDrop\quick-share'
python -m venv $quickShareEnv
$env:LANDROP_QUICK_SHARE_PYTHON = Join-Path $quickShareEnv 'Scripts\python.exe'
& $env:LANDROP_QUICK_SHARE_PYTHON -m pip install `
  'git+https://github.com/digitaldanis/multidrop.git@60119f5d32ae2c68ca755c04776e0d62b6a43489' `
  'bleak>=3.1,<4' 'winrt-Windows.Devices.WiFiDirect' 'winrt-Windows.Security.Credentials' `
  'winrt-Windows.Devices.Bluetooth.Rfcomm' 'winrt-Windows.Networking' 'winrt-Windows.Networking.Sockets'
```

Launch LanDrop from that PowerShell session, or launch WinLook with this LanDrop
helper bundled. Enable receiving in LanDrop's Receive tab or with the WinLook
LanDrop quick setting. On the phone, share a file using Quick Share,
select the PC ending in **(LanDrop)**, and match the verification code on both
screens before accepting. Files go into a per-transfer folder under
**Downloads → LanDrop Quick Share**.

The prototype announces itself over mDNS on active Wi-Fi, Ethernet, and Wi-Fi
Direct interfaces and listens on TCP port 53318. Windows Firewall must permit
the receiver on the active network. Discovery depends on the phone and Wi-Fi network. The
prototype supports receiving and sending individual files over Wi-Fi.
To send from Windows, open **Quick Share → Receive** on the phone and keep its
screen unlocked. On Android 12 and earlier, turn on Location for Quick Share
discovery. In LanDrop, choose files and select the phone in **Nearby
devices** on the Send tab. In WinLook, drop files on the pill and choose the
Quick Share device. If the phone is discoverable in LanDrop on the same
network, its LanDrop name can label an anonymous Quick Share broadcast.
Otherwise anonymous phones appear as **Nearby phone**.

With Bluetooth enabled, choose the device marked **Bluetooth** to connect
when a LAN connection is unavailable. Windows can send or receive over Bluetooth
and can negotiate a temporary Wi-Fi link with compatible Quick Share peers.
For transfers that start over Bluetooth and need a Wi-Fi link, the helper requests
Wi-Fi Direct first when supported and falls back to the peer's temporary Wi-Fi
hotspot. Transfers that start on a shared network use that connection. If a Wi-Fi
link cannot be negotiated, an incoming transfer of up to 512 KiB can finish over
Bluetooth. Windows sends up to 64 KiB over Bluetooth and removes the temporary
network connection when the transfer finishes. Availability depends on Bluetooth
peripheral support, the Wi-Fi adapter, and the Android Quick Share version.

## Transfer features

- Automatic LAN discovery over UDP broadcast, with manual IP fallback.
- Ethernet-first adapter selection on Windows, with Wi-Fi and direct-cable support.
- File, multi-file, and folder sending without ZIP staging.
- Parallel file workers for many small files.
- Transfer progress, speed display, pause/resume, cancel, and history.
- Pair-code receive protection and Quick Save modes.
- Trusted-device management.
- QR-based Wi-Fi Direct connections with an always-available stop control.
- LocalSend interoperability on Windows for devices on the same network.
- Secure remote invites for direct port-forwarded transfers or private overlay networks (such as Tailscale, Headscale, or WireGuard).

## Screenshots

Click any screenshot to view it at full size.

### Windows

| Receive | Send |
| --- | --- |
| [<img src="docs/screenshots/windows/receive.png" width="480" alt="LanDrop on Windows: receive screen and a completed transfer">](docs/screenshots/windows/receive.png) | [<img src="docs/screenshots/windows/send.png" width="480" alt="LanDrop on Windows: send screen with a nearby Android device">](docs/screenshots/windows/send.png) |

| Transfer history | Incoming transfer |
| --- | --- |
| [<img src="docs/screenshots/windows/transfer-history.png" width="480" alt="LanDrop on Windows: recent transfer history">](docs/screenshots/windows/transfer-history.png) | [<img src="docs/screenshots/windows/incoming-transfer.png" width="480" alt="LanDrop on Windows: incoming transfer approval">](docs/screenshots/windows/incoming-transfer.png) |

<details>
<summary>Wi-Fi Direct connection</summary>

[<img src="docs/screenshots/windows/wifi-direct.png" width="960" alt="LanDrop on Windows: Wi-Fi Direct QR pairing and stop control">](docs/screenshots/windows/wifi-direct.png)

</details>

### Android

| Receive | Send | Ready to send |
| --- | --- | --- |
| [<img src="docs/screenshots/android/receive.png" width="240" alt="LanDrop on Android: receive and Quick Save controls">](docs/screenshots/android/receive.png) | [<img src="docs/screenshots/android/send.png" width="240" alt="LanDrop on Android: file selection and nearby devices">](docs/screenshots/android/send.png) | [<img src="docs/screenshots/android/ready-to-send.png" width="240" alt="LanDrop on Android: selected files ready to send">](docs/screenshots/android/ready-to-send.png) |

| Incoming transfer | Transfer progress | Wi-Fi Direct |
| --- | --- | --- |
| [<img src="docs/screenshots/android/incoming-transfer.png" width="240" alt="LanDrop on Android: incoming transfer approval">](docs/screenshots/android/incoming-transfer.png) | [<img src="docs/screenshots/android/transfer-progress.png" width="240" alt="LanDrop on Android: transfer progress with pause and cancel controls">](docs/screenshots/android/transfer-progress.png) | [<img src="docs/screenshots/android/wifi-direct.png" width="240" alt="LanDrop on Android: Wi-Fi Direct QR pairing and stop control">](docs/screenshots/android/wifi-direct.png) |

## Repository Layout

- `src/` - Svelte desktop UI.
- `src-tauri/` - Rust desktop backend, discovery, transfer engine, Windows integration, and remote access prototype.
- `android/` - native Android client using Kotlin and Jetpack Compose Material 3.
- `docs/` - protocol and roadmap documentation.
- `tools/` - Windows validation and dataset helper scripts.
- `validation/` - repeatable two-device validation notes and manifests.

## Development Setup

For Windows development, install Node.js, Rust stable with the MSVC toolchain, and the Windows WebView2 runtime. For Android development, use JDK 17 and Android SDK Platform 36. The committed native libraries cover ARM64 and x86-64. Rebuilding the Rust bridge also requires the Android NDK.

```powershell
npm.cmd install
npm.cmd run check
& "$env:USERPROFILE\.cargo\bin\cargo.exe" check --manifest-path .\src-tauri\Cargo.toml
```

Run the Windows desktop app:

```powershell
npm.cmd run tauri:dev
```

Build the Windows desktop installer:

```powershell
npm.cmd run tauri:build
```

Build the Android debug APK:

```powershell
cd android
.\gradlew.bat :app:testDebugUnitTest :app:assembleDebug
cd ..
```

Install the Android debug APK through ADB:

```powershell
& "$env:LOCALAPPDATA\Android\Sdk\platform-tools\adb.exe" install -r .\android\app\build\outputs\apk\debug\app-debug.apk
```

For signed Android APKs, Play Store AABs, and the GitHub workflow, see [LanDrop releases](RELEASE.md).

## Network Notes

LanDrop is designed for local networks first. Windows filters out loopback and VPN-like interfaces for discovery, prefers Ethernet when available, and supports direct-cable IPv4 setup from the settings screen.

For best performance, use wired gigabit Ethernet, confirm both adapters negotiate at 1 Gbps or better, and keep both devices awake during large transfers.

## Remote Sharing

Remote sharing is experimental and always uses the dedicated secure remote port (`50502` by default), never the normal LAN transfer port (`50501`). It pins the receiving PC certificate and requires the secret included in the invite.

- **Direct internet** uses UPnP when available, or a manual TCP port forward. It cannot bypass double NAT or CGNAT.
- **VPN / overlay** needs no router port forwarding. Install and connect the same private overlay on the PC and phone (for example Tailscale, a self-hosted Headscale network, or WireGuard), enter the PC's overlay address/hostname in LanDrop, and create a VPN invite. The overlay remains an external dependency; LanDrop does not install or configure it.

## Security Notes

The local LAN path supports manual acceptance, optional pair code, and trusted-device Quick Save. Remote access should only expose the dedicated secure remote port, not the normal LAN transfer port.

## Validation

Use the validation helpers when testing on two real devices:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\Generate-LanDropTestDataset.ps1 -Profile smoke -OutputPath .\validation\datasets\smoke -Force
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\Export-LanDropManifest.ps1 -RootPath .\validation\datasets\smoke -OutputPath .\validation\manifests\source-smoke.json
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\Compare-LanDropManifest.ps1 -ReferenceManifest .\validation\manifests\source-smoke.json -CandidateManifest .\validation\manifests\receiver-smoke.json
```

See `validation/README.md` for the full two-PC soak and interruption test matrix.
