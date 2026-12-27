# ezviz-codec

Switch the **main stream** or **substream** of an EZVIZ H3c or H8c between **H.264 (AVC)** and **H.265 (HEVC)** from Linux. The camera encodes the video directly. You can keep H.265 on the main stream for recording and use H.264 on the substream for browser playback.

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

The output shows the model, firmware, current encoder settings, stream dimensions and supported codecs. If the SDK and RTSP already agree on the requested codec, the script skips the write.

### Pick a stream and codec interactively

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --aplicar
```

The terminal prompts are in Portuguese. Choose one stream per run.

| Prompt | Option 1 | Option 2 |
| --- | --- | --- |
| `Fluxo` (stream) | `principal` — main stream | `secundário` — substream |
| `Codec` | H.264 | H.265 |

Review the proposed change. At the final prompt, type **`H264`** or **`H265`** to match the requested codec. Press **Enter** to cancel. If you omit the IP, the script asks for it.

### Preview a change

Supplying both choices without `--aplicar` shows the proposed change without writing to the camera.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --fluxo secundario --codec H264
```

### Specify both choices on the command line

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

The SDK writes a 116-byte compression configuration for channel 1. The script reads that block, copies it and changes exactly one field.

| Stream | SDK field |
| --- | --- |
| Main | `struNormHighRecordPara.byVideoEncType` |
| Substream | `struNetPara.byVideoEncType` |

Before sending, the script checks that only the selected codec byte differs. The other stream, resolution, bitrate, frame rate, GOP, audio, recording-event settings and reserved bytes stay unchanged in the request. Even an unrecognized FPS code is preserved verbatim.

After confirmation, the script rechecks the profiles, RTSP streams, capabilities and current SDK block. It cancels if the state has changed. It then saves a backup and sends **one** write. It never retries a write or reboots the camera automatically.

A successful run prints **`Troca confirmada no SDK e no RTSP`**. This requires the full SDK readback to match the requested block, the selected RTSP codec to change as requested, both RTSP resolutions to remain unchanged and the other stream to retain its codec. Actual image quality and measured bandwidth may change with the codec even at the same configured bitrate.

## Undo a change

Each write creates a private JSON file in the directory from which you launched the script. The terminal prints its exact path. Use that path with `--voltar`.

```bash
python ezviz-codec.py "$CAM" --sdk "$SDK" --voltar ./ezviz-192.0.2.10-secundario-antes-EXAMPLE.json
```

This command proposes the previous codec **only for the stream recorded in the backup**. It uses the current camera configuration as the base, so a later codec change on the other stream is preserved. It requires confirmation and creates another backup before writing.

Restore checks the IP, model, firmware, channel, camera identifier when available and all non-codec bytes. If other parameters changed, inspect the current settings and select the desired codec directly. The tool also recognizes the original H3c and H8c backup formats. Legacy backups without a stream label belong to the substream.

Keep backups private. They contain network and device metadata and the compression block, but no password. The included `.gitignore` excludes generated backups, SDK archives and native libraries.

## Command reference

| Argument | Meaning |
| --- | --- |
| `IP` | Optional positional camera IPv4 address |
| `--sdk PATH` | Required path to the official Linux64 SDK archive or directory |
| `--consultar` | Read both streams. This is the default when no action or choices are supplied. |
| `--fluxo principal\|secundario` | Select the stream |
| `--codec H264\|H265` | Select the target codec |
| `--aplicar` | Prompt for any missing choices, then ask for confirmation |
| `--voltar FILE.json` | Restore the codec from a matching backup after confirmation |
| `--ajuda`, `--help` | Show help |
| `--versao`, `--version` | Show the version |

Choose at most one of `--consultar`, `--aplicar` and `--voltar`. The read-only and restore actions determine their own scope and take no stream or codec options. Without an action, supply either both choices for a preview or neither for a read-only check.

## Device observations and testing

The earlier model-specific scripts were used successfully on the following cameras with the Linux64 SDK 6.1.11.40. The unified script was tested with simulated devices. Other firmware revisions may expose different capabilities.

| Model | Firmware | Changes confirmed on hardware with earlier scripts |
| --- | --- | --- |
| CS-H3c-R100-1K2WFL | V5.3.8 build 251021 | Main stream and substream from H.265 to H.264 |
| CS-H8c-R100-1K2WKFL-BR | V5.3.8 build 230920 | Substream from H.265 to H.264 |

On these cameras, SDK resolution index 3 indicated 704×480 while RTSP delivered 768×432. ONVIF reported 768×432 on the H3c and 704×480 on the H8c. The script recognizes these combinations and keeps the original resolution index.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| SDK library fails to load | Verify the Linux x86-64 package. If the archive contains multiple SDK copies, point `--sdk` to its extracted `lib` directory. |
| Login or connection fails | Check the local camera password, local services, network access and device clock. Avoid repeated login attempts. |
| RTSP cannot be verified | Check `ffprobe -version`, local RTSP access and the camera's simultaneous connection limit. |
| The requested codec is unavailable | Check the options printed for that specific stream. Capabilities vary by model and firmware. |
| The SDK accepts a change but RTSP still shows the previous codec | Wait for the streams to reconnect, then run `--consultar`. If the discrepancy persists, a manual restart during a maintenance window may be necessary. |
| Additional settings changed or the result is uncertain | Keep the backup and run `--consultar` before attempting another change. The script reports unexpected SDK fields when available. |

When reporting a problem, include the model, firmware, script version and sanitized output. Remove IPs, local paths and identifiers. Never post a password, authenticated RTSP URL or backup.

## References

- [Hikvision channel compression configuration](https://open.hikvision.com/hardware/structures/NET_DVR_COMPRESSIONCFG_V30.html)
- [Hikvision stream compression fields](https://open.hikvision.com/hardware/structures/NET_DVR_COMPRESSION_INFO_V30.html)
- [Hikvision channel configuration commands](https://open.hikvision.com/hardware/definitions/NET_DVR_SetDVRConfig_CHANNEL.html)
- [FFmpeg ffprobe documentation](https://ffmpeg.org/ffprobe.html)

This independent utility does not bundle the Hikvision SDK. The SDK is distributed separately by Hikvision under its own terms.
