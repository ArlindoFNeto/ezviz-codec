# ezviz-codec

Adjust **resolution**, **frame rate (FPS)**, **keyframe interval (GOP)**, **video bitrate** or **codec (H.264 / H.265)** on compatible **EZVIZ C1C, C1C-B, H3c and H8c** cameras running a supported firmware revision. Choose the main stream or the substream. For example, you can shorten the substream’s keyframe interval while keeping the main stream’s recording settings intact.

Version 2.10 uses the **Hikvision Device Network SDK (HCNetSDK)** as the primary local interface. The SDK performs every configuration write, including restores. By default, the script checks both RTSP streams with `ffprobe`. For GOP changes, [SDK-only mode](#adjust-gop-with-the-sdk-alone) requires only the local SDK connection. ONVIF is optional and read-only. No EZVIZ Studio, cloud credentials or third-party Python packages are required.

> [!IMPORTANT]
> The camera may briefly interrupt both streams during a change. If you record continuously, schedule the operation accordingly. Start with a read-only check.

## Requirements

| Component | Requirement |
| --- | --- |
| Host | Linux x86-64, Python 3.10 or later |
| Video inspection | `ffprobe` 7 or later, included with FFmpeg. Optional when using `--sdk-only`. |
| Native library | [Hikvision Device Network SDK for Linux64](https://www.hikvision.com/en/support/tools/hitools/clf4633a00e385d6ea/) |
| Camera | A recognized single-channel C1C, C1C-B, H3c or H8c with local SDK access. All modes except `--sdk-only` also require two distinguishable RTSP streams. |
| Network | Direct IPv4 access. The SDK uses TCP 8000 and direct RTSP uses TCP 554. Optional ONVIF discovery starts on TCP 80 and may provide a different RTSP port. |
| Login | The local `admin` password, entered at a hidden prompt or stored in an optional [camera list](#optional-camera-list). |

On Arch Linux, install the dependencies if needed. For SDK-only GOP operations you can omit `ffmpeg`.

```bash
sudo pacman -S --needed python ffmpeg
```

Download the official **Device Network SDK_Linux64** package separately. The script accepts the original ZIP, a TAR archive or an extracted directory containing `libhcnetsdk.so` and `HCNetSDKCom/`. Use a trusted package because the script loads native code from it. Run the script as your regular user in a writable directory.

## Quick start

Run these commands from the directory containing `ezviz-codec.py`. Replace the example IP and SDK path with your own. Use the same SDK path for each camera and change the IP address.

```bash
CAM=192.0.2.10
SDK="$HOME/Downloads/EN-HCNetSDKV6.1.11.40_build20260922_linux64.zip"

python ezviz-codec.py "$CAM" --sdk "$SDK" --query
```

The output shows the model, firmware, codec, bitrate, rate control mode, resolution and other encoder settings for both streams. The explicit `--query` option also checks the available FPS, GOP and bitrate settings for the active resolutions. Omit the IP to select a saved camera or enter the address manually.

### Optional camera list

To choose a camera by name, copy [`.env.example`](.env.example) to `.env` **next to the script**. Use a private file because it contains plaintext local passwords. The following command creates the file with owner-only permissions if you do not have one yet.

```bash
test -e .env || install -m 600 .env.example .env
```

Edit the `CAMERAS` array in `.env`. Each line represents one camera. Copy, move or delete a line to change the menu. Put a comma between entries and leave the last entry without a comma.

```dotenv
CAMERAS='[
  {"name": "Front door", "ip": "192.0.2.10", "password": "replace-me"},
  {"name": "Garage", "ip": "192.0.2.20", "password": "replace-me-too"}
]'
```

Run without an IP. The menu numbers the cameras in array order and displays only their names and IPs. Choose a number to use the saved password, **M** for manual entry, or **Enter** to cancel.

```bash
python ezviz-codec.py --sdk "$SDK" --query
```

- Use UTF-8 and a JSON array inside `.env`. Each camera needs a name, a valid IPv4 address and a nonempty password. Spaces, `#`, `=` and `$` inside strings are literal. Write `\"` for a double quote and `\\` for a backslash. The script ignores full lines starting with `#` and never executes shell commands.
- A missing, unreadable, empty or invalid file returns to the manual IP and hidden password prompts. An empty array, duplicate key or incomplete camera also triggers manual entry. The script never tries multiple saved passwords.
- Supplying an IP skips the file entirely. With `--check-password`, you can still choose a saved camera, then enter the password twice manually. A rejected login stops the operation. See [Local login](#local-login).

### Adjust GOP with the SDK alone

Use **`--sdk-only`** for GOP operations on the main stream or the substream. It disables ONVIF, skips all RTSP connections and does not need `ffprobe`. The tool uses the camera's local SDK login on TCP 8000. The examples below use the `CAM` and `SDK` variables from Quick start.

| Mode | Configuration | Video checks |
| --- | --- | --- |
| `--sdk-only` | Read both encoders, change one GOP or restore a GOP-only backup | SDK readback only |
| `--no-onvif` | Full menu, SDK configuration, no ONVIF | RTSP codec and size checks. An experimental GOP change also takes a keyframe sample after successful readback. |
| Default | Full menu, SDK configuration, optional read-only ONVIF | RTSP checks |

Start with a read-only query.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --sdk-only --query
```

For an interactive adjustment, choose **1** for the main stream or **2** for the substream. Enter the desired GOP in frames. This mode goes directly to the GOP prompt.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --sdk-only --apply
```

For example, on a 6 FPS substream, changing GOP 40 to GOP 12 changes the nominal interval between I-frames from 6.67 seconds to 2 seconds. Enter **`12`** and then **`GOP 12`** to confirm. Press **Enter** to cancel. To preview the same request directly, use the command below. Append `--apply` when ready to send it.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --sdk-only --stream sub --gop 12
```

For the main stream, use `--stream main`. A 15 FPS main stream would use GOP 30 for a nominal two-second interval. When the SDK reports `FULL`, the frame rate in use is unknown. Changing the GOP preserves that mode.

**Firmware limits.** The [two documented H3c and H8c revisions](#h3c-and-h8c) returned an active GOP without an SDK range. With ONVIF disabled, version 2.10 allows an explicitly confirmed single-field trial on either stream of these revisions. A trial is available through `--sdk-only` or the full `--no-onvif --apply` menu (option **5**). You may increase or decrease the value. No extra experimental flag is needed for these two revisions. A missing range does not establish support for any particular number. Do not combine this trial with an FPS change. Advertised limits, read-only flags and conflicting metadata still apply. Other revisions need confirmed limits or the separate C1C procedure below.

**Verification.** The tool changes only `wIntervalFrameI` in the selected stream of a copy of the current 116-byte channel block. It saves a private backup, sends one request, and checks the camera identity and the full readback. `GOP confirmed by SDK` means the complete configuration matched the proposal, including all 114 bytes outside the GOP field. This mode cannot measure the delivered video. To check actual keyframe spacing separately, use `--no-onvif --stream sub --measure-gop` with RTSP and `ffprobe`.

The firmware can refuse a request or adjust other fields. If verification fails, inspect `--sdk-only --query` before considering any further write. The tool never retries a write automatically. To return to GOP 40 on the same substream, select it again, enter **`40`** and confirm with **`GOP 40`**. You can also restore a matching GOP-only backup using the path printed before the write.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --sdk-only --restore ./backups/ezviz-192.0.2.10-sub-before-EXAMPLE.json
```

### Local login

The script uses the same local `admin` login on TCP 8000 for every action. It signs in before checking ONVIF, reading the encoder settings or offering to change them. Use the local password for this particular camera. EZVIZ documents that changing the device's video encryption password also changes its local login password on supported products.

**If login fails with code 1**, stop retrying. Check the device IP, the local credential and the keyboard layout. Code 1 means the camera rejected the username or password. Code 153 indicates a locked account. Wait for the account to unlock before trying again. No write was sent in either case.

Once you have confirmed the credential, use the interactive menu to inspect the SDK options and select one change in the same session.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --no-onvif --check-password --apply
```

`--check-password` asks twice and compares the two entries locally before a single SDK login. A mismatch cancels the login. Matching entries can still contain the wrong password. If the password contains leading or trailing whitespace or a nonprinting character, the script asks before retaining it exactly as entered. Press **Enter** to cancel. Never include a password in a command line, bug report or screenshot.

### Check a new camera or firmware

Start with `--query` on each device. A recognized model name does not guarantee that the firmware accepts writes. Check the reported model, version, both stream sizes and the per-stream options. The script never probes compatibility by automatically trying different settings.

To check exactly what is available through the SDK and RTSP alone, disable all ONVIF requests for that run.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --query --no-onvif
```

You can also use `--no-onvif` with a preview, `--apply` or `--restore`. If the SDK cannot identify the camera, a read-only check may show a partial channel report and exit with status 2. Changes stay blocked until identification succeeds.

| Family or revision | What to expect |
| --- | --- |
| C1C 720p, `CS-C1C-D0-1D1WFR` | EZVIZ lists H.264 and up to 25 FPS. The script blocks H.265 requests for this revision. |
| C1C 1080p, `CS-C1C-D0-1D2WFR` | EZVIZ lists H.264 and up to 20 FPS. The same H.265 restriction applies. |
| C1C E0, `CS-C1C-E0-1E2WF-BR` | Firmware V5.3.2 build 250109 reported H.264 and H.265 on both encoders. The observed secondary stream uses SDK index 1 and delivers 704×396 over RTSP. |
| C1C-B | EZVIZ documents H.265. Check the codecs available on each stream before requesting a change. |
| H3c and H8c | Model suffixes and firmware revisions can differ. The script checks the active resolution, stream identity and advertised options at runtime. |

These FPS figures are model specifications. Actual choices depend on the stream and firmware. An encoder with a single supported codec can still expose bitrate, FPS or GOP controls. A private H.264 identifier is preserved for non-codec changes when RTSP and SDK capabilities agree. The script declines codec changes from that identifier.

### How the local interfaces work

1. The SDK logs in and reads device information (command 1100). The script checks the reported model, firmware, device identity and channel layout. It ignores the editable camera name. When the SDK omits identification data, the default mode can use ONVIF to identify the camera and its profiles.
2. The SDK reads the current channel configuration (1040) and encoder capabilities. Outside SDK-only mode, the script checks main and secondary RTSP streams on the same camera. It tries paired paths under `/ch1/`, `/Streaming/Channels/` and `/h264/ch1/` when using direct discovery. It stops on an explicit RTSP authentication failure.
3. ONVIF can supply missing profile URLs or setting limits, or distinguish regional FPS lists. With `--no-onvif`, only values common to both regional lists are used. When a GOP range is missing, a change requires one of the documented experimental paths. Other adjustments use their own limits.
4. After confirmation the script checks the camera state again, saves a backup and sends one SDK request (1041). It verifies the SDK readback and, unless `--sdk-only` is selected, both RTSP streams. No automatic retry or reboot is performed.

### Check or change the resolution

Read the **Current RTSP size** line for the actual frame size. `byResolution` is a one-byte index into the SDK's nominal resolution list for that stream. For example, the C1C E0 in the [device results](#c1c-read-only-results) delivers **704×396** on its substream while its only index is **1**, labeled **352×240**. Both describe the same active setting. Selecting that label again cannot request a different size. The two D0 units have the same limitation with a different index. These observations apply to the tested firmware versions.

Look for `Alternative sizes`. The `(nominal)` label identifies sizes reported by the SDK. Use a listed size in pixels, for example `1280x720`. A size must map to a unique alternative index on the selected stream. The script filters out sizes that would prevent it from identifying the two streams reliably. It requires both main dimensions to be larger than the corresponding substream dimensions. It also checks any SDK limits for FPS, GOP and bitrate at the target resolution before proposing a change.

Preview the main stream at 720p without writing anything.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --no-onvif --stream main --resolution 1280x720
```

To send the request, append `--apply` and confirm with **`1280x720`**. In the interactive menu choose **7** and select the size. A resolution change is a separate operation. Only `byResolution` changes in the outbound SDK block. The script keeps codec, FPS, bitrate, GOP, audio and the other stream intact in that request.

The firmware can refuse the request, adjust other parameters or deliver a different size. The script compares the complete SDK block and both RTSP streams after the request. If verification fails, check the camera with `--query`. A mismatch can prevent a safe restore if the current streams can no longer be identified or other fields changed. The script never tries unlisted indices or retries a write automatically.

#### Switch the H3c or H8c substream by its actual size

Version 2.9 recognizes the same two substream sizes on both of these tested cameras.

| Model | Firmware |
| --- | --- |
| `CS-H3c-R100-1K2WFL` | V5.3.8 build 251021 |
| `CS-H8c-R100-1K2WKFL-BR` | V5.3.8 build 230920 |

Select the RTSP size directly with `--apply`. You can switch in either direction without an earlier backup.

| Size to select | SDK index | Nominal SDK label |
| --- | --- | --- |
| `768x432` | 3 | 704×480 |
| `512x288` | 1 | 352×240 |

To go from 512×288 back to 768×432, run the menu. Add `--no-onvif` if you want to disable optional ONVIF reads.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --apply
```

1. Choose **2** for the substream and **7** for resolution.
2. Enter **`768X432`** or select the corresponding numbered option.
3. Check that the proposed substream change is 512×288 to 768×432, SDK index 1 to 3. Confirm with **`768X432`**. **Enter** cancels.

For a direct preview, run the command below. Append `--apply` to request the change and confirm when prompted.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --no-onvif --stream sub --resolution 768x432
```

The script also accepts the nominal label for the alternative index. The confirmation always uses the expected RTSP size. It creates a fresh backup before sending the change. Use `--restore` only when you want to restore a saved value. After the write, check for `Resolution confirmed by SDK and RTSP` and the expected size. The firmware may briefly interrupt both streams.

For this mapping, the script requires one of the exact model and build pairs above, the two listed nominal sizes, a matching main stream (index 27 at 1920×1080 or 19 at 1280×720) and an active RTSP size that agrees with the table. Both field tests used index 27. Other models and builds retain their own checks.

#### Recover an unrecognized substream size

If the actual size differs from the requested or mapped size, the script reports the discrepancy and returns status 5. Check with `--query` before considering another write. On the [two revisions below](#h3c-and-h8c), an unknown size at index 1 can produce a partial read (status 2). In that case the only change allowed is a confirmed return to index 3 using the original resolution backup. Use the printed `--restore` command and confirm `768x432` after reviewing the proposal. This restriction does not apply to the two recognized sizes on the listed H3c and H8c revisions.

This recovery requires native SDK identification, a matching camera, firmware, IP and channel, direct `/ch1/main` and `/ch1/sub` streams, both codecs still H.264, the main stream still 1920×1080 at index 27, the same two nominal substream choices and an original 768×432 substream at index 3. The substream must still be smaller than the main stream and the other 115 SDK bytes must match the backup. Restoration still depends on camera acceptance and a final SDK and RTSP check. No new resolution mapping is assumed for other operations.

### Adjust FPS and GOP

FPS sets the number of frames per second. GOP sets the interval between I-frames **in frames**. Divide GOP by FPS to estimate the interval in seconds. For example, at 10 FPS, GOP 40 corresponds to about four seconds and GOP 20 to about two seconds.

These commands are **previews**. Choose the stream with `--stream main` (main) or `--stream sub` (substream) on either camera. Use settings supported by that stream.

```bash
# Change only FPS. Keep the existing GOP in frames.
python ezviz-codec.py "$CAM" --sdk "$SDK" --stream main --fps 15

# Change only GOP. Keep the existing FPS.
python ezviz-codec.py "$CAM" --sdk "$SDK" --stream sub --gop 20

# Set both together in one request.
python ezviz-codec.py "$CAM" --sdk "$SDK" --stream sub --fps 15 --gop 30
```

To apply a change, append `--apply` to the chosen command and review the proposed values. For example, to request 15 FPS and a 30-frame GOP, run the following command and type **`15/30`** at the prompt. Press **Enter** to cancel.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --stream sub --fps 15 --gop 30 --apply
```

Changing FPS alone changes the time between I-frames if the GOP stays fixed. To keep the same nominal time interval, set both values together. For example, 10 FPS with GOP 40 and 15 FPS with GOP 60 both give about four seconds. Actual keyframe spacing can vary with the encoder and scene.

The read-only check prints a limited diagnostic for C1C cameras, and for other cameras with missing timing options. Look for `SDK FPS/GOP diagnostics`. It includes recognized timing fields from the stream and its active resolution. Numeric lists in that diagnostic can be SDK indices. Use the decoded values under `FPS options` and `GOP range` for CLI arguments. A current value such as 4 FPS or GOP 60 alone does not establish the range the firmware accepts.

The script checks timing options for the active resolution and codec before sending a change. It uses SDK capabilities and, when enabled, read-only ONVIF Media2 or Media1 options. Values must be representable by the SDK. A missing range for one setting does not prevent changing the other when its limits are available. Check `--query` on each camera because supported values can differ.

`FULL` denotes the SDK's full frame rate mode and `AUTO` denotes automatic mode. Neither indicates a measured FPS. The script keeps these modes during unrelated changes and can restore them from a matching backup. An unknown raw FPS code is preserved when changing GOP, bitrate or codec. The script will decline to overwrite an unknown code if it cannot safely restore it.

### Measure frame rate and keyframe spacing without changing the camera

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --no-onvif --stream sub --measure-gop
```

Use `main` for the main stream, especially when the SDK reports `FULL`. When presentation timestamps are available, strictly increasing and span at least one second, the script estimates the average frame rate from the number of decoded frame intervals divided by elapsed video time. This sample does not change the SDK frame rate setting. The script selects the first video track and uses `ffprobe` to count decoded frames between successive frames marked as keyframes. It also reports elapsed time when usable timestamps are available. It samples up to 45 seconds of video. Scene changes, stream startup and lost frames can affect the result. A sample with fewer than two keyframes is inconclusive and returns status 4 in this read-only mode. The measurement does not establish which GOP settings the camera accepts.

### Optional GOP test for the two C1C revisions below

The D0 and E0 units in the [read-only results](#c1c-read-only-results) supplied an active GOP but no range over the SDK. Ordinary GOP changes stay blocked without confirmed limits. If ONVIF is available, first try a regular `--query` with ONVIF enabled. Use the normal GOP command if a range is available.

**Experimental**. The script provides an explicit option for these two model and firmware pairs when the SDK identifies the camera, no range is available from the enabled interfaces and no ambiguous GOP field is detected. The option permits a shorter numeric GOP on one stream at a time. It cannot be combined with resolution, FPS, bitrate or codec changes. It cannot override a reported range. Hardware acceptance is unverified. The camera may reject the change, adjust other fields or interrupt both streams.

For a substream already set to 4 FPS and GOP 60, the nominal interval is 15 seconds. Preview a reduction to 8 frames (2 seconds at 4 FPS) with the following command.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --no-onvif --stream sub --gop 8 --experimental-gop
```

Append `--apply` to request the change. Type **`GOP 8`** at the final prompt. The script saves a private backup and sends one request. After successful SDK readback and RTSP format checks it samples the selected stream. A different or inconclusive sample never triggers a second write. The write command reports the configuration verification result separately from this measurement.

To restore the previous GOP while its range is still missing, use the matching GOP-only backup. Substitute the path printed by the script. For an original value of 60, confirm with **`GOP 60`**.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --no-onvif --restore ./backups/ezviz-192.0.2.10-sub-before-EXAMPLE.json --experimental-gop
```

### Adjust the video bitrate

To preview a change to **768 kbps** on the substream, use the following command.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --stream sub --bitrate 768
```

Check the stream, current bitrate, supported values and proposed setting. To proceed, add `--apply`.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --stream sub --bitrate 768 --apply
```

Type **`768`** at the confirmation prompt. Press **Enter** to cancel. For the main stream, use `--stream main` with a bitrate supported by that stream. The CLI accepts whole kilobits per second and handles the SDK encoding internally.

- **VBR** keeps a variable bitrate. A higher limit can preserve detail in busy scenes. Actual bandwidth depends on the scene and the encoder's quality settings.
- **CBR** keeps a constant bitrate target. Raising it generally increases bandwidth and storage use when recording that stream.

The script reads bitrate limits or presets from the SDK for the selected stream and resolution. If those are missing and ONVIF is enabled, it queries the ONVIF encoder options for the current codec and profile. It stops if the options are unavailable, inconsistent or exclude the requested value. With only ONVIF limits available and a preset currently active, choose a standard SDK bitrate within the reported range.

### Use the interactive menu

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --apply
```

The **Encoder settings (SDK)** table shows both streams side by side. At **Choose a stream**, enter **1** for the main stream or **2** for the substream. **Choose a setting** shows the active codec and current values. Press **Enter** to cancel at any menu or at the final confirmation. Set `NO_COLOR=1` to turn off terminal colors. Redirected output uses plain text.

| Choice | Change | Final confirmation |
| --- | --- | --- |
| 1 | Set H.264 | `H264` |
| 2 | Set H.265 | `H265` |
| 3 | Set the video bitrate | Repeat the requested number in kbps, such as `768` |
| 4 | Set FPS only | The requested FPS, such as `15` |
| 5 | Set GOP only | The requested number of frames, such as `20`. For a trial without a range, enter `GOP 20`. |
| 6 | Set FPS and GOP together | Both numbers in `FPS/GOP` order, such as `15/30` |
| 7 | Set resolution | The selected size, such as `1280x720` |

Each run targets one stream. FPS and GOP can be set together. Run codec, resolution and bitrate changes separately. If the selected setting is already active, the script skips the write.

### Preview a codec change

Supplying both choices without `--apply` shows the proposed change without writing to the camera.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --stream sub --codec H264
```

### Apply a codec change

For example, to set the substream to H.264, run the following command. It still requires confirmation.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --stream sub --codec H264 --apply
```

Use any of the following argument pairs to select a different target.

| Target | Arguments |
| --- | --- |
| Main stream → H.264 | `--stream main --codec H264` |
| Main stream → H.265 | `--stream main --codec H265` |
| Substream → H.264 | `--stream sub --codec H264` |
| Substream → H.265 | `--stream sub --codec H265` |

Codec and stream names are case-insensitive. The script also accepts `H.264`, `H.265` and `substream`.

## What the script preserves

The SDK writes a 116-byte compression block for channel 1. The script copies the current block and verifies that every byte outside the requested fields is identical. The SDK uses `struNormHighRecordPara` for the main stream and `struNetPara` for the substream.

| Setting | SDK field inside the selected stream | Field size |
| --- | --- | --- |
| Codec | `byVideoEncType` | 1 byte |
| Resolution | `byResolution` | 1 byte |
| Video bitrate | `dwVideoBitrate` | 4 bytes |
| Frame rate | `dwVideoFrameRate` | 4 bytes |
| GOP | `wIntervalFrameI` | 2 bytes |

Changing FPS or GOP preserves codec, bitrate, VBR or CBR mode, image quality setting, resolution, audio, event recording settings, reserved bytes and the entire other stream. Only the requested fields that differ from the current configuration are written to the copy.

The script cancels if the identity, capabilities or current SDK block change during confirmation. It also checks for changes to the RTSP formats and any ONVIF profiles used in that run.

When the SDK identified the camera at login, the script rechecks the model, firmware and device identifier before each post-write channel read. A mismatch stops verification immediately. If the identity cannot be read, the script can use the remaining verification attempt. A persistent failure or a mismatch leaves the write unconfirmed (exit status 5). The script never repeats the write or rolls it back automatically. Check the device with `--query` before taking further action. Use `--sdk-only --query` in SDK-only mode.

Outside SDK-only mode the script also probes both RTSP streams again. A successful change requires all unrelated SDK fields and the other stream to remain unchanged. Both RTSP sizes must stay the same unless the selected action changes resolution. When only ONVIF could identify the device at login, the script retains its profile checks before the write and SDK and RTSP verification afterward. That path cannot independently confirm the native identity.

- **Resolution** — `Resolution confirmed by SDK and RTSP` means that the SDK returned the exact proposed block and RTSP showed the expected dimensions with both codecs and the other stream preserved.
- **SDK-only GOP** — `GOP confirmed by SDK` confirms the full SDK readback. RTSP is skipped.
- **FPS and GOP with RTSP** — `Timing confirmed by SDK` means the entire SDK block matches the proposed settings. The RTSP check confirms that both streams kept their codecs and dimensions. Use `--measure-gop` for a separate keyframe sample. A successful experimental GOP change includes that sample automatically.
- **Bitrate** — `Bitrate confirmed by SDK` means the camera reports the requested kbps and both RTSP codecs are unchanged. Firmware may translate between a preset and an equivalent custom value. The RTSP check verifies codecs and dimensions. It does not measure network throughput.
- **Codec** — `Codec confirmed by SDK and RTSP` means both the SDK and the selected RTSP stream report the new codec, and the other stream kept its codec.

## Undo a change

Before each confirmed write, the script saves a private JSON file under `./backups/`, relative to the directory where you launched it. It creates the directory on demand and cancels the write if the backup fails. Read-only checks, previews and cancellations create no backup. Pass the exact path printed in the terminal to `--restore`. Older backups can stay in their original locations.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --restore ./backups/ezviz-192.0.2.10-sub-before-EXAMPLE.json
```

Restore reads only the settings identified by the backup and applies them to a fresh copy of the camera configuration. A combined FPS and GOP change restores both if both changed. Follow the prompt for the exact confirmation text, including `FULL` or `AUTO` when applicable. A resolution backup records the previous measured RTSP size and restores the previous SDK index. A bitrate backup restores only the bitrate. A codec backup restores only the codec. Confirm the proposed value to create another backup and send one write.

Restore checks the IP, model, firmware, channel and camera identifier when available. For resolution, bitrate, FPS and GOP restores, all bytes outside the selected fields must still match the backup. For a codec restore, a later codec change on the other stream is allowed. If other settings have changed, review them with `--query` and select the desired value directly. Backups from version 2.1 are supported. Backups from version 2.0 and the original model-specific scripts restore codecs. Legacy backups without a stream label belong to the substream.

Keep backups private. They contain network and device metadata and the compression block. The script never saves passwords in backups. The JSON field names and stream identifiers retain their original spelling for compatibility. Keep `.env`, backups, SDK archives and native libraries out of version control.

## Command reference

| Argument | Meaning |
| --- | --- |
| `IP` | Optional IPv4 address. Supplying it bypasses the saved camera list. |
| `--sdk PATH` | Required path to the official Linux64 SDK archive or directory |
| `--check-password` | Compare two hidden password entries locally before logging in |
| `--measure-gop` | Sample frame rate and keyframe spacing over RTSP with `--stream`, read-only |
| `--sdk-only` | Use HCNetSDK alone for GOP queries, adjustment and restore. Automatically disables ONVIF and RTSP. |
| `--experimental-gop` | Explicit trial flag for the documented C1C revisions without a reported range. Optional on the listed H3c and H8c revisions with ONVIF disabled. |
| `--query` | Read both streams and check available settings. Omitting all actions and choices runs a basic read-only check. |
| `--no-onvif` | Use the SDK and RTSP exclusively. Disable ONVIF discovery and supplemental reads. |
| `--stream main\|sub` | Select the stream |
| `--resolution WIDTHxHEIGHT` | Select a unique alternative by its nominal or mapped RTSP size |
| `--codec H264\|H265` | Select the target codec |
| `--bitrate KBPS` | Set the video bitrate in whole kbps and keep the current rate control mode |
| `--fps FPS` | Set the frame rate in frames per second |
| `--gop FRAMES` | Set the I-frame interval in frames |
| `--apply` | Prompt for any missing choices, then ask for confirmation |
| `--restore FILE.json` | Restore the saved setting from a matching backup after confirmation |
| `-h`, `--help` | Show help |
| `--version` | Show the version |

Choose at most one of `--query`, `--measure-gop`, `--apply` and `--restore`. Use `--query` and `--restore` without stream or setting options. For a preview, supply `--stream` with `--resolution`, `--codec`, `--bitrate`, `--fps`, `--gop` or the pair `--fps` and `--gop`. Running with just the camera IP and `--sdk` performs a basic read-only check.

### Compatibility with earlier commands

The CLI and prompts are in English. Existing commands still work with `--consultar`, `--aplicar`, `--voltar`, `--medir-gop`, `--somente-sdk`, `--sem-onvif`, `--conferir-senha`, `--gop-experimental`, `--fluxo`, `--resolucao`, `--resolução`, `--ajuda` and `--versao`. The stream values `principal`, `secundario` and `secundário` are also accepted.

## Device observations and testing

The local regression suite simulates the SDK, ONVIF and video streams without contacting a physical camera or loading the proprietary SDK. It checks both streams, byte preservation, backups, credentials and post-write identity on Linux x86-64 with Python 3.10 through 3.14. The test harness is maintained separately from the distributed script.

### C1C read-only results

Three physical cameras were queried with HCNetSDK 6.1.11.40 using `--consultar --sem-onvif` in v2.4. SDK identification and direct RTSP access through `/ch1/main` and `/ch1/sub` worked on all three.

| Model and firmware | Units | Codecs advertised by both encoders | Secondary resolution reported by the SDK | Secondary RTSP video |
| --- | --- | --- | --- | --- |
| CS-C1C-D0-1D2WFR-BR · V5.2.8 build 230707 | 2 | H.264 | Index 3 · 704×480 | H.264 · 768×432 |
| CS-C1C-E0-1E2WF-BR · V5.3.2 build 250109 | 1 | H.264 and H.265 | Index 1 · 352×240 | H.264 · 704×396 |

All three cameras delivered 1920×1080 H.264 on the main stream. The SDK reported 10 FPS with GOP 30 on the main stream and 4 FPS with GOP 60 on the substream. These settings correspond to nominal intervals of 3 and 15 seconds respectively. Both substreams on the D0 units and the E0 substream were set to 512 kbps VBR.

| Revision | Stream | Advertised bitrate (kbps) | Decoded fixed FPS choices |
| --- | --- | --- | --- |
| D0 | Main | 32–2048 | 1, 2, 4, 6, 8, 10, 12, 15, 16, 18, 20 |
| D0 | Secondary | 32–768 | 1, 2, 4, 6, 8, 10, 12, 15, 16, 18, 20 |
| E0 | Main | 32–1792 | 1, 2, 4, 6, 8, 10, 12, 15, 16, 18, 20, 22 |
| E0 | Secondary | 32–512 | 1, 2, 4, 6, 8, 10 |

The E0 unit was already at its reported bitrate ceiling on both streams. The script accepts its secondary resolution mapping only for the exact E0 model and firmware above, with a single advertised secondary resolution of 352×240 at index 1 and a measured secondary size of 704×396. The main stream must match index 27 at 1920×1080 or index 19 at 1280×720. Only the 1920×1080 combination was observed on hardware. The 1280×720 combination and restoration were tested in simulation. All three units advertised index 19 for the main stream and a single index for the substream.

None of the six streams exposed a GOP range in these SDK-only checks. The configuration tests for these C1C units used a simulated SDK and replayed settings. Physical C1C writes remain unconfirmed.

### H3c and H8c

Earlier model-specific scripts were used successfully on the following cameras with Linux64 SDK 6.1.11.40. The unified script also has simulated coverage for both families. Available settings depend on the firmware.

| Model | Firmware | Changes observed on hardware |
| --- | --- | --- |
| CS-H3c-R100-1K2WFL | V5.3.8 build 251021 | Main stream and substream from H.265 to H.264. Substream from 768×432 to 512×288 and back to 768×432. |
| CS-H8c-R100-1K2WKFL-BR | V5.3.8 build 230920 | Substream from H.265 to H.264 and from 768×432 to 512×288. |

On both tested devices, substream index 3 indicated 704×480 while RTSP delivered 768×432. After switching to index 1, the nominal size was 352×240 and the observed size was 512×288. ONVIF reported 768×432 on the H3c and 704×480 on the H8c. The script checks these dimensions without pinning the camera to a particular firmware build. It accepts a limited set of 16:9 substream sizes (768×432 or 704×396) at SDK index 3 when the main stream matches and the mapping is unambiguous. It keeps the original resolution index during unrelated changes. The H8c reported H.264 substream options including 10 and 15 FPS, GOP 1–400 and 256–768 kbps via ONVIF. Check the values reported by your own camera.

Read-only results from version 2.6 using `--consultar --sem-onvif` on these two devices are shown below. All four streams used H.264 and VBR.

| Camera | Main stream at 1920×1080 | Substream at 768×432 | SDK bitrate range in kbps (main / sub) |
| --- | --- | --- | --- |
| H8c | 15 FPS · 2048 kbps · GOP 60 | 6 FPS · 768 kbps · GOP 40 | 256–2048 / 256–768 |
| H3c | FULL · 1024 kbps · GOP 100 | 6 FPS · 768 kbps · GOP 40 | 256–1024 / 256–768 |

At the active resolutions both cameras advertised H.264 and H.265 and the same fixed FPS choices (1, 2, 4, 6, 8, 10, 12, 15, 16, 18, 20 and 22). Neither SDK-only report gave a GOP range. The nominal substream keyframe interval is about 6.67 seconds. Both substreams were already configured at the upper bitrate limit reported for index 3. Limits at index 1 may differ.

Later field tests used version 2.7 on the H8c and version 2.8 on the H3c. Each camera accepted substream index 1. Two RTSP checks after each change and another connection confirmed 512×288. The main stream and the other SDK fields stayed unchanged. The H3c retained its FULL frame rate mode on the main stream and 6 FPS, 768 kbps VBR and GOP 40 on the substream.

The earlier versions blocked the menu after the change because the nominal label did not match the live RTSP size. The user confirmed the return to 768×432 on the physical H3c with version 2.9. The return on the H8c has been tested in simulation.

SDK-only GOP changes and restores on both streams of the two documented revisions have been tested with a simulated native SDK. The tests block ONVIF, RTSP and `ffprobe` and verify changes at the byte level. Firmware acceptance of GOP writes on physical devices remains unconfirmed.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| A model is recognized but a setting is missing | Verify the exact model suffix, firmware, active codec and available values with `--query`. If you used `--no-onvif`, repeat the read-only check without that flag to allow complementary reads. |
| Device identification is incomplete | Make sure local services are enabled. A working RTSP URL alone cannot confirm SDK write support. |
| SDK library fails to load | Verify the Linux x86-64 package. If the archive contains multiple SDK copies, point `--sdk` to its extracted `lib` directory. |
| SDK login code 1 or 153 | Stop retrying. See [Local login](#local-login). Changing ONVIF flags does not affect SDK sign-in. |
| SDK login code 7 | Check the IP and access to the local SDK service on TCP 8000. |
| RTSP cannot be verified | Check `ffprobe -version`, local RTSP access and the camera's simultaneous connection limit. |
| The requested codec is unavailable | Check the options printed for that specific stream. Capabilities vary by model and firmware. |
| FPS or GOP options are unavailable | Check the active profile with `--query`. For the listed H3c and H8c units, see [SDK-only GOP](#adjust-gop-with-the-sdk-alone). |
| Bitrate options are missing or the value is rejected | Run `--query` and check the selected stream, current codec, resolution and advertised values. Keep the backup if the SDK refused the request. |
| The SDK accepts a change but RTSP still shows the previous codec | Wait for the streams to reconnect, then run `--query`. If the discrepancy persists, a manual restart during a maintenance window may be necessary. |
| Additional settings changed or the result is uncertain | Keep the backup and run `--query` before attempting another change. The script reports unexpected SDK fields when available. |

When reporting a problem, include the model, firmware, script version and sanitized output. For missing timing options, include the `SDK FPS/GOP diagnostics` lines from `--query`. Remove IPs, local paths and identifiers. Never post a password, `.env` file, authenticated RTSP URL or backup.

## References

- [EZVIZ local login password](https://support.ezviz.com/faq/article/How-should-I-set-the-login-password-for-local-connectivity-features-supported)
- [Hikvision SDK error codes](https://open.hikvision.com/hardware/definitions/NET_DVR_GetErrorMsg.html)
- [EZVIZ C1C 720p and 1080p specifications](https://www.ezviz.com/br/product/c1c/9686)
- [EZVIZ C1C-B specifications](https://www.ezviz.com/br/product/c1c-b/36279)
- [EZVIZ ONVIF models and firmware requirements](https://support.ezviz.com/faq/article/Whether-EZVIZ-devices-support-ONVIF-protocol)
- [Hikvision device identification fields](https://open.hikvision.com/hardware/structures/NET_DVR_DEVICECFG_V40.html)
- [Hikvision channel compression configuration](https://open.hikvision.com/hardware/structures/NET_DVR_COMPRESSIONCFG_V30.html)
- [Hikvision stream compression fields](https://open.hikvision.com/hardware/structures/NET_DVR_COMPRESSION_INFO_V30.html)
- [Hikvision encoder capabilities](https://open.hikvision.com/hardware/XMLs/DEVICE_ENCODE_ALL_ABILITY_V20.html)
- [Hikvision channel configuration commands](https://open.hikvision.com/hardware/definitions/NET_DVR_SetDVRConfig_CHANNEL.html)
- [FFmpeg ffprobe documentation](https://ffmpeg.org/ffprobe.html)

This independent utility does not bundle the Hikvision SDK. The SDK is distributed separately by Hikvision under its own terms.
