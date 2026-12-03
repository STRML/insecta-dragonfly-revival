# Collated Community Threads & External References

A structured index of all public forum threads, videos, and project pages tied to the Insecta Dragonfly, Thorax, SimNerve, and ODrive 6DOF ecosystem.

---

## XSimulator.net Threads

| Thread | Author & Date | URL | Key Technical Takeaways |
|---|---|---|---|
| **Universal 6DoF Recessed Simulator** | `RobsonSwiss` (Jun 2017) | `https://www.xsimulator.net/community/threads/universal-6dof-recessed-simulator.10080/` | Jonathan Robson's pre-commercial 6DOF prototype (`<70 kg` platform, `750 W` motors, `±300 mm` soft / `±350 mm` hard stroke, Type A DIY kit vs. Type B pre-assembled kit). |
| **Review INSECTA TECH Dragonfly CV1.C Build** | `Red_shift` (Jan 18, 2019) | `https://www.xsimulator.net/community/threads/insecta-tech-dragonfly-cv1-c-build.12943/` | Early belt-driven Dragonfly CV1.C review. Confirmed real physical hardware, sleek/compact design, quiet operation. Documented mechanical tube/gearbox binding fixed by Jonathan with revised tubes and 1 mm thicker spacer rings. |
| **InsectaTech Dragonfly - New** | `falkenfoxton97`, `IANFXUSA`, `KNX873` (Sep 3, 2019) | `https://www.xsimulator.net/community/threads/insectatech-dragonfly-new.13450/` | US Dragonfly orders & assembly photos. Clarified Insecta tiering (*Fire Ant 2/4/6* vs. *Dragonfly 6DOF*). `IANFXUSA` mounted a real Boeing 737 IPECO seat with custom brackets from Jonathan and reported a motor driver board failure (Mar 2020). |
| **ODrive Turnigy 190kv BLDC 6DOF - Here we go again** | `SilentChill` (2019–2020) | `https://www.xsimulator.net/community/threads/odrive-turnigy-190kv-bldc-6dof-here-we-go-again.13879/` | Foundational DIY ODrive 6DOF build thread that popularized InsectaTech's custom-patched ODrive firmware and `my_config.json` templates. |
| **Need suggestions for new motor driver boards 6DOF** | `IANFXUSA` (Dec 13, 2020) | `https://www.xsimulator.net/community/threads/need-suggestions-for-new-motor-driver-boards-6dof.15392/` | Follow-up from Dragonfly owner `IANFXUSA` reporting repeated ODrive instability; confirms 24VDC 60A PSU, Ethernet card/interface, 3-pin motor cables, and 5-pin encoder cables. |
| **Flypt Filter Research (or why doesnt my rig move right?)** | `Insecta Tech - The Roach`, `HANNIBAL`, `Historiker` (Feb 2020) | `https://www.xsimulator.net/community/threads/flypt-filter-research-or-why-doesnt-my-rig-move-right.14480/` | Jonathan's FlyPT Mover washout tuning advice: `EMALP(50–200)` for crispness, `EMAHP(up to 500)` for return speed (cited `LP=200, HP=500` for *DCS World*). |
| **ODESC (Odrive) - BLDC - Linear Actuator (WYBO 200 / WYBO CONTROLLER)** | `Will974` | `https://www.xsimulator.net/community/threads/odesc-odrive-bldc-linear-actuator-wybo-200-wybo-controller.16834/` | `Will974`'s WYBO Controller (`wybosimu.com`) for running stock ODrive `0.5.4`/`0.5.6` firmware over Ethernet/Wi-Fi. |
| **Reading back ODrive 3.6 24V Firmware** | `Hindley-Milner` (Feb 18, 2024) | `https://www.xsimulator.net/community/threads/reading-back-odrive-3-6-24v-firmware.18533/` | Troubleshooting thread after losing custom firmware on one ODrive 3.6 24V board and hitting zero-padded DFU readback issues. Led to `PeterW` ("Project Phoenix") and `Will974` (`WYBO Controller`). |
| **[WIP] 6DOF Odrive/BLDC CNC DIY build** | `chiarelloa` (Jan 23, 2026) | `https://www.xsimulator.net/community/threads/wip-6dof-odrive-bldc-cnc-diy-build.19828/` | CNC-machined 6DOF rig (`SFU1610` 10 mm pitch, `6064 200KV` BLDC, `MarketBase v3.6 48V` ODrive clones, `USR-TCP232-T2` Ethernet-to-Serial, optical endstops). Dropped Insecta/SilentChill firmware due to 2 ms streaming freezes and released patched ODrive `fw-v0.5.6` source (`odrive/wip-6dof-odrive-firmware.zip` in this repo!). |

---

## Hackaday.io, Reddit, YouTube & Marketplaces

| Platform | Title / Entry | URL | Key Details |
|---|---|---|---|
| **Hackaday.io** | *Thorax - DIY* by Jonathan Robson (Feb 1, 2021) | `https://hackaday.io/project/177239-thorax-diy` | Official `SimNerve` (`SimNERVE_UI.zip`), `vJoy`, and serial-locked `ODriveFirmware(48-56V).zip` release. Confirms Jonathan's per-board hardware-serial lifetime license scheme and EMI-filtered USB / Ethernet-to-UART advice. |
| **YouTube** | `@insectatech7539` (Jul 2019 – Dec 2020) | `https://www.youtube.com/@insectatech7539` | 4 official videos: *DragonFly Race Room*, *DragonFly Flight Bracket Video*, *Thorax Crash 1*, *Melvin Drift Test*. |
| **YouTube** | `SilentChill` — *DIY 6DOF Part 3 - Software and oDrives* (Mar 27, 2020) | `https://www.youtube.com/watch?v=aaMdAVFBgMA` | Community build guide using InsectaTech custom ODrive firmware and FlyPT Mover. |
| **Reddit** | `r/simracing` — *Experience with this 6DOF sim from Insecta already?* (Feb 2017) | `https://www.reddit.com/r/simracing/comments/5v29x6/experience_with_this_6dof_sim_from_insecta_already/` | Earliest ~$10k 6DOF discussion with `u/InsectaTech`. |
| **Reddit** | `r/simracing` — *Insecta Thorax 21 DD wheelbase?* (Mar 2021) | `https://www.reddit.com/r/simracing/comments/m63djh/insecta_thorax_21_dd_wheelbase/` | Discussion of Thorax 21 (~$850, 21 Nm) & Taurus/Tarsus 21 active pedals; skepticism over CGI renders vs. real XSimulator Dragonfly builds. |
| **Granite Devices** | *Simucube ActivePedal announced* (`hicks12`, Dec 1, 2022) | `https://community.granitedevices.com/t/simucube-activepedal-announced/8844` | Quotes Insecta's *Tarsus21* ("eSports passive" & "SimuPro Active — Follow the curve") marketing copy. |
| **Carbonite.co.za** | Used Insecta Thorax / Tarsus Classifieds (Jul 2025 – Jul 2026) | `https://carbonite.co.za/index.php?threads/thorax-9nm-dd-wheel.1122756/` · `https://carbonite.co.za/index.php?threads/30nm-insecta-thorax-direct-drive-wheel-base-and-pedals.1105156/` | Confirms commercial Thorax 8/9/21/30 Nm wheelbases and Tarsus 2 pedals shipped in South Africa and confirms `insecta.tech` is defunct. |
| **ODrive Discourse** | `Jonathan_Robson` — *ASCII protocol collision* (Sep 2, 2019) & *ABI encoder without calibration* (Sep 6, 2019) | `https://discourse.odriverobotics.com/t/ascii-protocol-collision/2645` · `https://discourse.odriverobotics.com/t/set-up-abi-encoder-without-calibration-or-index-search/2397` | Jonathan debugging UART ASCII command collisions and AS5047/ABI encoder startup on ODrive. |
| **ODrive Discourse** | `Wickie` (`PeterW`) — *Simulator rig with ODrive* (Apr 17, 2020) | `https://discourse.odriverobotics.com/t/simulator-rig-with-odrive/935` | Confirms Insecta Tech helped `PeterW` solve a PSU sequencing bug that prevented ODrive brake-resistor calibration. |
| **WYBOSimu** | `Will974` — WYBO Controller | `https://wybosimu.com` | Raspberry Pi Ethernet/Wi-Fi-to-USB bridge for running stock ODrive firmware on 6DOF rigs. |
