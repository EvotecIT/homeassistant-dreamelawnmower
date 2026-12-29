# Dreame & MOVA Lawn Mowers for Home Assistant

![Dreame & MOVA Lawn Mowers for Home Assistant](assets/dreame-mova-social.png)

[![Marketplace Catalog](https://img.shields.io/badge/Marketplace-Catalog-41BDF5.svg?style=for-the-badge)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=EvotecIT&repository=homeassistant-dreamelawnmower&category=integration)
[![CI](https://img.shields.io/github/actions/workflow/status/EvotecIT/homeassistant-dreamelawnmower/validate.yml?branch=main&style=for-the-badge&label=CI)](https://github.com/EvotecIT/homeassistant-dreamelawnmower/actions/workflows/validate.yml)
[![License](https://img.shields.io/github/license/EvotecIT/homeassistant-dreamelawnmower?style=for-the-badge)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/EvotecIT/homeassistant-dreamelawnmower?style=for-the-badge)](https://github.com/EvotecIT/homeassistant-dreamelawnmower/stargazers)


Bring your Dreame or MOVA robotic mower into Home Assistant. Start, pause, and
send it home, mow just the zone you pick, see where it is on your garden map,
and look back at recent runs, all without opening the vendor app.

![Dreame A2 in Home Assistant with the Lawn Mower Card](https://raw.githubusercontent.com/EvotecIT/lovelace-lawn-mower-card/main/assets/lawn-mower-card-dashboard-preview-light.png)

*Shown with the separately installed [Lawn Mower Card](https://github.com/EvotecIT/lovelace-lawn-mower-card).
The integration also works with standard Home Assistant cards.*

## What you get

- **Everyday control:** start, pause, and dock, plus mowing of a chosen zone,
  spot, or edge.
- **Know what it's doing:** state, battery, charging, rain protection, faults,
  and maintenance.
- **Your garden map** with the mower's live position, and an on-demand 3D view
  on supported mowers.
- **Schedules** you can switch on and off, plus notifications and ready-made
  automations, such as skipping a run when the lawn is wet.
- **History** of recent runs with their maps and, where available, photos and
  battery use.
- **Live camera** on supported mowers.

Works with the same account you use in the Dreamehome or MOVAhome app. Check
the [supported mower list](docs/supported-mowers.md) first: model, firmware,
and account region decide which extras your mower gets. Requires
**Home Assistant 2025.1.0 or newer**.

[Set up a dashboard for each mower](docs/dashboard.md) using Marketplace or HACS.

## Installation

### Home Assistant 2026.11 and newer

[![Open this repository in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=EvotecIT&repository=homeassistant-dreamelawnmower&category=integration)

1. Open **Settings → Marketplace** and search for **Dreame Lawn Mower**.
2. Open the project and select **Install**.
3. Continue into the **Dreame Lawn Mower** setup flow.

If the project is missing from your catalog, choose **Add from link** and enter
`https://github.com/EvotecIT/homeassistant-dreamelawnmower`. Adding a custom repository
requires a GitHub connection.

A first installation can open setup without a restart. For updates, follow the
restart prompt shown by Home Assistant.

Existing HACS installations migrate automatically when Home Assistant upgrades
to 2026.11. The repository metadata remains in `hacs.json`.

### Home Assistant 2026.10 and older: HACS

[![Open this repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=EvotecIT&repository=homeassistant-dreamelawnmower&category=integration)

1. Open the repository with the button above. Alternatively, in HACS choose
   **Custom repositories**, add `https://github.com/EvotecIT/homeassistant-dreamelawnmower`,
   and select **Integration**.
2. Download **Dreame Lawn Mower** and restart Home Assistant.
3. Open **Settings → Devices & services → Add integration**, then choose
   **Dreame Lawn Mower**.

If adding the integration fails, follow the
[dependency installation checks](docs/troubleshooting.md#integration-cannot-be-added)
to find the package installer error and check DNS connectivity.

### Manual

1. Download the repository and copy `custom_components/dreame_lawn_mower` into your
   Home Assistant `config/custom_components` directory.
2. Restart Home Assistant.
3. Add **Dreame Lawn Mower** from **Settings → Devices & services**.

### Add the optional dashboard card

After the integration discovers your mower, install **Lawn Mower Card** from
[Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=EvotecIT&repository=lovelace-lawn-mower-card&category=plugin)
on Home Assistant 2026.11 or newer, or from
[HACS → Dashboard](https://my.home-assistant.io/redirect/hacs_repository/?owner=EvotecIT&repository=lovelace-lawn-mower-card&category=plugin)
on earlier versions. Reload the dashboard, choose **Edit dashboard → Add card →
Lawn Mower Card**, and select your mower. The card detects the map, history, and
camera when the integration provides them. Standard Home Assistant cards can
also control the mower.

## Removal

1. Disable or update automations and dashboard cards that use this mower.
2. Open **Settings → Devices & services → Dreame Lawn Mower**. Open the menu
   for the mower's integration entry and choose **Delete**. Repeat for each
   mower you want to remove.
3. After deleting all its entries, uninstall **Dreame Lawn Mower** through
   **Settings → Marketplace** on HA 2026.11 or newer, or through HACS on older HA
   versions. For a manual installation, remove
   `config/custom_components/dreame_lawn_mower`. Restart Home Assistant.

Deleting an entry removes its saved map preview, observation history, video
provisioning material, and cached LAN video identity and endpoint. It does not
unpair the mower from Dreamehome or MOVAhome, change its onboard schedules, or
send a stop command. Use the vendor app to manage the mower independently.
Update or remove the separately installed Lawn Mower Card as needed.

Downloaded video runtime files are shared by entries and remain under
`config/.storage/dreame_lawn_mower/xp2p-runtime`. After removing all entries
and stopping Home Assistant, you may delete that runtime directory if you no
longer need it. Files you explicitly exported, recordings, and backups are
separate from entry storage and are not deleted by this integration.

## Configuration

1. Choose **Dreame** or **MOVA**, matching the app you use.
2. Enter the same account region, username, and password as in that app.
3. Select your mower, then open its Home Assistant device page to check state,
   battery, and the available controls.
4. Open **Configure** to adjust polling, maps, notifications, or live video.

For a dashboard with maps and history, [add Lawn Mower Card](#add-the-optional-dashboard-card).

Live video requires a supported mower, a provisioned account, and a Linux
x86_64 or aarch64 Home Assistant host. Opening the camera never starts the mower.
See [live video setup](docs/live-video.md) before troubleshooting playback.

## Documentation

| I want to… | Guide |
| --- | --- |
| Check my mower model and feature support | [Supported mowers](docs/supported-mowers.md) |
| Set up entities and integration options | [Configuration](docs/configuration.md) · [Entity reference](docs/entities.md) |
| Manage schedules, mowing targets, and preferences | [Mowing controls and settings](docs/mowing-controls.md) |
| Configure maps, themes, saved previews, or 3D | [Maps and 3D](docs/maps.md) |
| Use the camera or change retention behavior | [Live video](docs/live-video.md) |
| Send alerts and build automations | [Notifications and automations](docs/notifications.md) |
| Schedule mowing around wet soil or irrigation without YAML | [Easy mowing setup](docs/soil-moisture-mowing.md) |
| See the dashboard and device page | [Screenshots](docs/screenshots.md) |
| Diagnose a problem | [Troubleshooting](docs/troubleshooting.md) |
| Understand what task history keeps, and its limits | [Task history and diagnostics](docs/task-history.md) |
| Check qualification evidence and remaining quality work | [Quality qualification](docs/quality.md) |

Map routes show observed movement, not verified cut-area coverage. Map display
and selection are supported; editing no-go areas, virtual walls,
or garden geometry is not. Confirm the map and target before any mowing action,
and keep movement and maintenance operations supervised.

## Checking manual drive

In **Developer tools → Actions**, run `dreame_lawn_mower.remote_control_preflight`.
With one mower, leave **Config entry ID** blank. With several mowers, open
**Developer tools → Template** and enter `{{ config_entry_id('lawn_mower.garden') }}`.
Replace `lawn_mower.garden` with the target mower’s entity ID. Copy the rendered
ID into the action’s **Config entry ID** field (`entry_id`).

The action checks current eligibility without sending a drive command.
User calls require read access to the selected mower. Mower controls such as Stop, Pause and Cancel interrupt a pending readiness
check. Only one check can run per mower at a time.
A pass applies only to that check.
The mower can change state, and every movement runs its own checks.

Downloaded diagnostics include the latest check, its time, fault evidence and
delivery status. A cloud reply does not confirm physical movement. The MQTT
section shows the region, subscription state, last message and last applied
state times, reconnects, subscription retries and fallback reads.

## Support

[Report a problem or model](https://github.com/EvotecIT/homeassistant-dreamelawnmower/issues/new/choose)
with the mower model, firmware, account region, and what failed. Reproduce the
problem once and download integration diagnostics **before** restarting Home
Assistant. Review attachments for credentials, tokens, serial numbers, and
location data before posting.

## Contributing

Use the [development guide](docs/development.md) for checks and safe probes,
the [Python library guide](docs/python-library.md) for scripts, and the
[roadmap](docs/roadmap.md) for planned work. Protocol and video research belong
in the contributor docs, not in normal setup.

## Sponsor

Support development and maintenance through
[GitHub Sponsors](https://github.com/sponsors/PrzemyslawKlys).
Sponsorship is optional; these projects remain open source.

## More for your Home Assistant home

Other integrations and dashboards we maintain:

- [Lawn Mower Card](https://github.com/EvotecIT/lovelace-lawn-mower-card) — A dashboard for mower state, maps, and controls.
  The [custom mower picture](docs/maps.md#appearance-and-rotation) also appears
  on its interactive map and turns with the mower, using the integration's setting.
- [KEF](https://github.com/EvotecIT/homeassistant-kef) — Local control for modern and legacy speaker families.
- [Devialet](https://github.com/EvotecIT/homeassistant-devialet) — Local speaker control, with Dione support.
- [Siegenia](https://github.com/EvotecIT/homeassistant-siegenia) — Local control for supported window controllers.
- [EasyControlX](https://github.com/EvotecIT/homeassistant-easycontrolx) — Connect supported Windows and macOS hosts.
- [Waste Pickup Planner](https://github.com/EvotecIT/lovelace-waste-pickup-planner) — Waste collection dates, bin overviews, cards, and badges.

For a native app connected to the same Home Assistant setup:

- [CasaRay](https://casaray.dev/) — rooms, devices, cameras, and home activity on
  iPhone, iPad, and Mac.
- [Tactra Remote](https://tactra.dev/) — media players, speakers, and TV controls
  on iPhone, iPad, Apple Watch, and Mac.

Neither app is required to use this project.

### Support diagnostics

Download diagnostics before retrying a failed update. The report uses the cached mower
snapshot and preserves the last update result without requesting another refresh. A
snapshot can remain available after a timeout. Review the file before sharing it.
