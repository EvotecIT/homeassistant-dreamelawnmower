# A dashboard for each mower

Home Assistant’s standard lawn mower card works as soon as the integration is set up.
The optional [Lawn Mower Card](https://github.com/EvotecIT/lovelace-lawn-mower-card)
adds a map, schedules and run history when the mower supplies them.

1. [Install the card from Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=EvotecIT&repository=lovelace-lawn-mower-card&category=plugin).
   On Home Assistant 2026.10 and earlier, [open HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=EvotecIT&repository=lovelace-lawn-mower-card&category=plugin) and install it under Dashboards.
2. Reload the browser. In **Settings → Dashboards**, create a dashboard or open an existing one.
3. Choose **Edit dashboard → Add card → Lawn Mower Card**. Select the mower, choose **Hero**, then **Dashboard** under Composition.
4. Save the card. For another mower, duplicate it and select the other entity. Check the displayed name and map before using the controls.

For YAML dashboards, replace the example entity with the ID from the device page.

```yaml
type: custom:lawn-mower-card
entity: lawn_mower.garden
layout: hero
hero_layout: dashboard
```

A missing map can mean the mower has no saved map or the account cannot read it.
A missing camera can mean the model has no supported stream or access is restricted.
History requires a completed task with a readable summary. See [model support](supported-mowers.md)
and [what history measures](task-history.md). If a dashboard reports incompatible data,
update both the integration and card, restart Home Assistant and reload the browser.
