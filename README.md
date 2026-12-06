# cpufreq-monitor

A live per-core CPU frequency monitor for the Linux terminal.
It draws colored bars, per-core sparklines, and an ASCII chart of the frequency over time.

The script is one Python file. It uses only the Python standard library.

![cpufreq-monitor in a terminal](screenshot.png)

## Features

- The current frequency, a colored bar, and the load (%) for each core.
- A sparkline with the frequency history for each core.
- A chart of the average frequency of all cores, with a time axis.
  A dot (`•`) marks the frequency of the fastest core.
- A header with the CPU model, cpufreq driver, governor, energy performance preference (EPP), turbo state, and frequency range.
- The average, minimum, maximum, and peak frequency.
- The layout adapts to the terminal size and redraws immediately on resize.
- An ASCII-only mode and a mode without colors.

## Requirements

- Linux.
- Python 3.8 or later.
- A terminal with 256 colors. Use `--no-color` if your terminal does not support them.

The script reads `/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq`.
If cpufreq is not available, the script reads `cpu MHz` from `/proc/cpuinfo`.
It reads the load from `/proc/stat`. It does not need root access.

## Installation

Clone the repository:

```bash
git clone https://github.com/asluchevskiy/cpufreq-monitor.git
```

Optionally, create a link in a directory that is in your `PATH`:

```bash
ln -s "$PWD/cpufreq-monitor/cpufreq.py" ~/.local/bin/cpufreq
```

## Usage

```bash
./cpufreq.py              # update every 1 second
./cpufreq.py -i 0.5       # update every 0.5 seconds
./cpufreq.py -g 10        # limit the chart height to 10 rows
./cpufreq.py --ascii      # use only ASCII characters
./cpufreq.py --once       # print one snapshot and exit
```

### Options

| Option | Default | Description |
| --- | --- | --- |
| `-i`, `--interval SECONDS` | `1` | Update interval. |
| `-g`, `--graph-height ROWS` | `20` | Maximum chart height. `0` hides the chart. |
| `-n`, `--history N` | `2000` | Number of samples to keep. |
| `--ascii` | off | Use only ASCII characters. |
| `--no-color` | off | Disable colors. The `NO_COLOR` environment variable also disables colors. |
| `--once` | off | Print one snapshot without the chart and exit. |

### Keys

| Key | Action |
| --- | --- |
| `q`, `Esc`, `Ctrl+C` | Quit. |
| `+` | Make the update interval longer. |
| `-` | Make the update interval shorter. |

## License

[MIT](LICENSE)
