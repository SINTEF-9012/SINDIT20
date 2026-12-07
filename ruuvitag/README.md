# RuuviTag

Data from RuuviTag sensor is gathered using telegraf together with the `ruuvitag_datacollector.py` script.
In addition, an influxdb instance must be set up, and an MQTT broker must be running.
See the Mosquitto MQTT broker below for information about how to start the Mosquitto MQTT broker.
To discover local RuuviTag sensors broadcasting on local bluetooth, run the RuviTag Discoverer script.

## RuuviTag Discoverer
The script `ruvitag_discoverer.py` can be executed to discover RuuviTag sensors.

Executing the script:
```BASH
poetry run python ruvitag_discoverer.py --timeout=20 --no-print-mac --no-print-data
```
will provide a set of discovered mac addresses of RuuviTag sensors, broadcasting on nearby bluetooth.


## Telegraf
Telegraf is a server-based agent can collect and sends metrics and events for a diverse range of sources and sinks.

To start an instance of Telegraf, provide a configuration file:
```BASH
telegraf --config telegraf.conf
```

To run telegraf with multiple configuration files, specify config directory:
```BASH
telegraf --config-directory /path/to/telegraf.d
```

### InfluxDB token
The configurations in `telegraf.d/` contain no InfluxDB token: Telegraf reads it from the environment when it starts.
`toyfactory.telegraf.conf` uses `INFLUX_TOKEN` and `ruuvitag.telegraf.conf` uses `INFLUX_WRITE_ALL`.
Create a token in InfluxDB with write access to the buckets the configuration writes to, and set it in the shell that starts Telegraf without putting it in a file or in the shell history:
```BASH
read -rs INFLUX_TOKEN && export INFLUX_TOKEN
telegraf --config telegraf.d/toyfactory.telegraf.conf
```
If the variable is not set, Telegraf sends an empty token and InfluxDB refuses the writes.
Never write a token into these files: the repository's gitleaks hook (`.gitleaks.toml`) rejects a commit that contains one.

**Upgrading:** earlier versions of `toyfactory.telegraf.conf` contained a token, which stays public in the git history.
On every InfluxDB instance that accepted it: create a new token, start Telegraf with it as above, check that new points arrive in the buckets, then delete the old token in InfluxDB.

## Mosquitto MQTT broker

install the Mosquitto MQTT broker, and start the broker:
```BASH
mosquitto
```
Mosquitto starts an MQTT broker that listens on `localhost:1883`.
You may use the `mosquitto_sub` command to subscribe to topic messages. For example:
```BASH
mosquitto_sub -t 'telegraf/ruuvi/#'
```
