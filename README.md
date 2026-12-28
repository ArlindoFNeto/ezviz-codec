# ezviz-codec

Adjust **frame rate (FPS)**, **keyframe interval (GOP)**, **video bitrate** or **codec (H.264 / H.265)** on an EZVIZ H3c or H8c. Choose the main stream or the substream. For example, you can shorten the substream’s keyframe interval while keeping the main stream’s recording settings intact.

The script works over the local network. It uses ONVIF to identify the camera and stream URLs, the Hikvision Device Network SDK to configure the encoder, and `ffprobe` to verify both RTSP streams. It needs no EZVIZ Studio, cloud credentials or third-party Python packages.

> [!IMPORTANT]
> The camera may briefly interrupt both streams during a change. If you record continuously, schedule the operation accordingly. Start with a read-only check.

## Requirements

| Component | Requirement |
| --- | --- |
| Host | Linux x86-64, Python 3.10 or later |
| Video inspection | `ffprobe` 7 or later, included with FFmpeg |
| Native library | [Hikvision Device Network SDK for Linux64](https://www.hikvision.com/en/support/tools/hitools/clf4633a00e385d6ea/) |
| Camera | H3c or H8c with two distinct video profiles, ONVIF, RTSP and the local SDK enabled |
| Network | Direct IPv4 access to the camera. ONVIF discovery starts on TCP 80, the SDK uses TCP 8000 and RTSP uses the advertised port, normally TCP 554. |
| Login | The local `admin` password. The terminal hides the password as you type. |

On Arch Linux, install the dependencies if needed.

```bash
sudo pacman -S --needed python ffmpeg
```

Download the official **Device Network SDK_Linux64** package separately. The script accepts the original ZIP, a TAR archive or an extracted directory containing `libhcnetsdk.so` and `HCNetSDKCom/`. Use a trusted package because the script loads native code from it. Run the script as your regular user in a writable directory.

## Quick start

Run these commands from the directory containing `ezviz-codec.py`. Replace the example IP and SDK path with your own. The same SDK package works for both models.

```bash
CAM=192.0.2.10
SDK="$HOME/Downloads/EN-HCNetSDKV6.1.11.40_build20260922_linux64.zip"

python ezviz-codec.py "$CAM" --sdk "$SDK" --consultar
```

The output shows the model, firmware, codec, bitrate, rate control mode, resolution and other encoder settings for both streams. The explicit `--consultar` option also checks the available FPS, GOP and bitrate settings for the active resolutions. If you omit the IP, the script asks for it.

### Adjust FPS and GOP

FPS sets the number of frames per second. GOP sets the interval between I-frames **in frames**. Divide GOP by FPS to estimate the interval in seconds. For example, at 10 FPS, GOP 40 corresponds to about four seconds and GOP 20 to about two seconds.

These commands are **previews**. Choose the stream with `--fluxo principal` (main) or `--fluxo secundario` (substream) on either camera. Use settings supported by that stream.

```bash
# Change only FPS. Keep the existing GOP in frames.
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo principal --fps 15

# Change only GOP. Keep the existing FPS.
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo secundario --gop 20

# Set both together in one request.
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo secundario --fps 15 --gop 30
```

To apply a change, append `--aplicar` to the chosen command and review the proposed values. For example, to request 15 FPS and a 30-frame GOP, run the following command and type **`15/30`** at the prompt. Press **Enter** to cancel.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo secundario --fps 15 --gop 30 --aplicar
```

Changing FPS alone changes the time between I-frames if the GOP stays fixed. To keep the same nominal time interval, set both values together. For example, 10 FPS with GOP 40 and 15 FPS with GOP 60 both give about four seconds. Actual keyframe spacing can vary with the encoder and scene.

The script checks timing options for the active resolution and codec before sending a change. It uses SDK capabilities and read-only ONVIF Media2 or Media1 options. Values must be representable by the SDK. A missing range for one setting does not prevent changing the other when its limits are available. Check `--consultar` on each camera because supported values can differ.

`FULL` denotes the SDK's full frame rate mode and `AUTO` denotes automatic mode. Neither indicates a measured FPS. The script keeps these modes during unrelated changes and can restore them from a matching backup. An unknown raw FPS code is preserved when changing GOP, bitrate or codec. The script will decline to overwrite an unknown code if it cannot safely restore it.

### Adjust the video bitrate

To preview a change to **768 kbps** on the substream, use the following command.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo secundario --bitrate 768
```

Check the stream, current bitrate, supported values and proposed setting. To proceed, add `--aplicar`.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo secundario --bitrate 768 --aplicar
```

Type **`768`** at the confirmation prompt. Press **Enter** to cancel. For the main stream, use `--fluxo principal` with a bitrate supported by that stream. The CLI accepts whole kilobits per second and handles the SDK encoding internally.

- **VBR** keeps a variable bitrate. A higher limit can preserve detail in busy scenes. Actual bandwidth depends on the scene and the encoder's quality settings.
- **CBR** keeps a constant bitrate target. Raising it generally increases bandwidth and storage use when recording that stream.

The script reads bitrate limits or presets from the SDK for the selected stream and resolution. If those are missing, it queries the ONVIF encoder options for the current codec and profile. It stops if the options are unavailable, inconsistent or exclude the requested value. With only ONVIF limits available and a preset currently active, choose a standard SDK bitrate within the reported range.

### Use the interactive menu

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --aplicar
```

The prompts are in Portuguese. The first menu (`Fluxo`) selects the stream. Choose **1** for the main stream or **2** for the substream. The second menu (`Ajuste`) selects the change.

| Choice | Change | Final confirmation |
| --- | --- | --- |
| 1 | Set H.264 | `H264` |
| 2 | Set H.265 | `H265` |
| 3 | Set the video bitrate | Repeat the requested number in kbps, such as `768` |
| 4 | Set FPS only | The requested FPS, such as `15` |
| 5 | Set GOP only | The requested number of frames, such as `20` |
| 6 | Set FPS and GOP together | Both numbers in `FPS/GOP` order, such as `15/30` |

Each run targets one stream. FPS and GOP can be set together. Run codec and bitrate changes separately. If the selected setting is already active, the script skips the write.

### Preview a codec change

Supplying both choices without `--aplicar` shows the proposed change without writing to the camera.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo secundario --codec H264
```

### Apply a codec change

For example, to set the substream to H.264, run the following command. It still requires confirmation.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo secundario --codec H264 --aplicar
```

Use any of the following argument pairs to select a different target.

| Target | Arguments |
| --- | --- |
| Main stream → H.264 | `--fluxo principal --codec H264` |
| Main stream → H.265 | `--fluxo principal --codec H265` |
| Substream → H.264 | `--fluxo secundario --codec H264` |
| Substream → H.265 | `--fluxo secundario --codec H265` |

Codec names are case-insensitive. The script also accepts `H.264`, `H.265` and `secundário` with the accent.

## What the script preserves

The SDK writes a 116-byte compression block for channel 1. The script copies the current block and verifies that every byte outside the requested fields is identical. The SDK uses `struNormHighRecordPara` for the main stream and `struNetPara` for the substream.

| Setting | SDK field inside the selected stream | Field size |
| --- | --- | --- |
| Codec | `byVideoEncType` | 1 byte |
| Video bitrate | `dwVideoBitrate` | 4 bytes |
| Frame rate | `dwVideoFrameRate` | 4 bytes |
| GOP | `wIntervalFrameI` | 2 bytes |

Changing FPS or GOP preserves codec, bitrate, VBR or CBR mode, image quality setting, resolution, audio, event recording settings, reserved bytes and the entire other stream. Only the requested fields that differ from the current configuration are written to the copy.

After confirmation, the script rechecks the profiles, RTSP streams, capabilities and current SDK block. If the state changed, the script cancels. Otherwise it saves a backup and sends **one** write. It never retries a write or reboots the camera automatically.

The script then reads the SDK configuration and probes both RTSP streams again. A successful change requires all other SDK fields and both effective resolutions to remain unchanged.

- **FPS and GOP** — `Ajuste confirmado no SDK` means the entire SDK block matches the proposed settings. The RTSP check confirms that both streams kept their codecs and dimensions. It does not measure actual frame cadence or count frames between keyframes.
- **Bitrate** — `Bitrate confirmado no SDK` means the camera reports the requested kbps and both RTSP codecs are unchanged. Firmware may translate between a preset and an equivalent custom value. The RTSP check verifies codecs and dimensions. It does not measure network throughput.
- **Codec** — `Troca confirmada no SDK e no RTSP` means both the SDK and the selected RTSP stream report the new codec, and the other stream kept its codec.

## Undo a change

Each write creates a private JSON file in the directory from which you launched the script. The terminal prints its exact path. Use that path with `--voltar`.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --voltar ./ezviz-192.0.2.10-secundario-antes-EXAMPLE.json
```

Restore reads only the settings identified by the backup and applies them to a fresh copy of the camera configuration. A combined FPS and GOP change restores both if both changed. Follow the prompt for the exact confirmation text, including `FULL` or `AUTO` when applicable. A bitrate backup restores only the bitrate. A codec backup restores only the codec. Confirm the proposed value to create another backup and send one write.

Restore checks the IP, model, firmware, channel and camera identifier when available. For bitrate, FPS and GOP restores, all bytes outside the selected fields must still match the backup. For a codec restore, a later codec change on the other stream is allowed. If other settings have changed, review them with `--consultar` and select the desired value directly. Backups from version 2.1 are supported. Backups from version 2.0 and the original model-specific scripts restore codecs. Legacy backups without a stream label belong to the substream.

Keep backups private. They contain network and device metadata and the compression block, but no password. The included `.gitignore` excludes generated backups, SDK archives and native libraries.

## Command reference

| Argument | Meaning |
| --- | --- |
| `IP` | Optional positional camera IPv4 address |
| `--sdk PATH` | Required path to the official Linux64 SDK archive or directory |
| `--consultar` | Read both streams. This is the default when no action or choices are supplied. |
| `--fluxo principal\|secundario` | Select the stream |
| `--codec H264\|H265` | Select the target codec |
| `--bitrate KBPS` | Set the video bitrate in whole kbps and keep the current rate control mode |
| `--fps FPS` | Set the frame rate in frames per second |
| `--gop FRAMES` | Set the I-frame interval in frames |
| `--aplicar` | Prompt for any missing choices, then ask for confirmation |
| `--voltar FILE.json` | Restore the saved setting from a matching backup after confirmation |
| `--ajuda`, `--help` | Show help |
| `--versao`, `--version` | Show the version |

Choose at most one of `--consultar`, `--aplicar` and `--voltar`. Use `--consultar` and `--voltar` without stream or setting options. For a preview, supply `--fluxo` with `--codec`, `--bitrate`, `--fps`, `--gop` or the pair `--fps` and `--gop`. Running with just the camera IP and `--sdk` performs a basic read-only check.

## Device observations and testing

The earlier model-specific scripts were used successfully on the following cameras with the Linux64 SDK 6.1.11.40. The unified script (v2.2) was tested with simulated devices. Bitrate, FPS and GOP changes still need verification on physical cameras. Other firmware revisions may expose different capabilities.

| Model | Firmware | Changes confirmed on hardware with earlier scripts |
| --- | --- | --- |
| CS-H3c-R100-1K2WFL | V5.3.8 build 251021 | Main stream and substream from H.265 to H.264 |
| CS-H8c-R100-1K2WKFL-BR | V5.3.8 build 230920 | Substream from H.265 to H.264 |

On these cameras, SDK resolution index 3 indicated 704×480 while RTSP delivered 768×432. ONVIF reported 768×432 on the H3c and 704×480 on the H8c. The script recognizes these combinations and keeps the original resolution index. The H8c reported H.264 substream options including 10 and 15 FPS, GOP 1–400 and 256–768 kbps via ONVIF. Check the values reported by your own camera.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| SDK library fails to load | Verify the Linux x86-64 package. If the archive contains multiple SDK copies, point `--sdk` to its extracted `lib` directory. |
| Login or connection fails | Check the local camera password, local services, network access and device clock. Avoid repeated login attempts. |
| RTSP cannot be verified | Check `ffprobe -version`, local RTSP access and the camera's simultaneous connection limit. |
| The requested codec is unavailable | Check the options printed for that specific stream. Capabilities vary by model and firmware. |
| FPS or GOP options are unavailable | Check the active profile with `--consultar`. If only one parameter has verified options, request it on its own. |
| Bitrate options are missing or the value is rejected | Run `--consultar` and check the selected stream, current codec, resolution and advertised values. Keep the backup if the SDK refused the request. |
| The SDK accepts a change but RTSP still shows the previous codec | Wait for the streams to reconnect, then run `--consultar`. If the discrepancy persists, a manual restart during a maintenance window may be necessary. |
| Additional settings changed or the result is uncertain | Keep the backup and run `--consultar` before attempting another change. The script reports unexpected SDK fields when available. |

When reporting a problem, include the model, firmware, script version and sanitized output. Remove IPs, local paths and identifiers. Never post a password, authenticated RTSP URL or backup.

## References

- [Hikvision channel compression configuration](https://open.hikvision.com/hardware/structures/NET_DVR_COMPRESSIONCFG_V30.html)
- [Hikvision stream compression fields](https://open.hikvision.com/hardware/structures/NET_DVR_COMPRESSION_INFO_V30.html)
- [Hikvision encoder capabilities](https://open.hikvision.com/hardware/XMLs/DEVICE_ENCODE_ALL_ABILITY_V20.html)
- [Hikvision channel configuration commands](https://open.hikvision.com/hardware/definitions/NET_DVR_SetDVRConfig_CHANNEL.html)
- [FFmpeg ffprobe documentation](https://ffmpeg.org/ffprobe.html)

This independent utility does not bundle the Hikvision SDK. The SDK is distributed separately by Hikvision under its own terms.
