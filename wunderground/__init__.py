"""Weather Underground personal weather station -> Home Assistant collector.

Polls api.weather.com for each configured station's current observation and
publishes its temperature to Home Assistant over MQTT discovery. Built for the
hummingbird-feeder heat lamp, which follows the outdoor temperature: Home
Assistant has no Weather Underground integration, and the API key belongs in
1Password and officepi's rendered .env, never in Home Assistant.

    config          environment-driven settings              (stdlib only)
    readings        value objects + response classification  (stdlib only)
    api             the PWS current-observation API          (stdlib urllib)
    metrics         which gauges the collector publishes     (stdlib only)
    homeassistant   discovery + state messages, never-fail publish
    job             one API call per station -> metrics -> Home Assistant

No InfluxDB: Home Assistant is the only consumer.
"""
