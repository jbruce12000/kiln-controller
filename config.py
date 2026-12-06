import logging
import os

########################################################################
#
#   General options

### Logging
log_level = logging.INFO
log_format = "%(asctime)s %(levelname)s %(name)s: %(message)s"

### Server
listening_port = 9099

########################################################################
# Cost Information
#
# This is used to produce the actual cost during a run. My kiln has three
# elements that when my switches are set to high, consume 9460 watts.
kwh_rate = 0.1319  # cost per kilowatt hour per currency_type to calculate cost to run job
kw_elements = 9.460  # if the kiln elements are on, the wattage in kilowatts
currency_type = "$"  # Currency Symbol to show when calculating cost to run job

########################################################################
#
# Hardware Setup (uses BCM Pin Numbering)
#
# kiln-controller.py uses SPI interface from the blinka library to read
# temperature data from the adafruit-31855 or adafruit-31856.
# Blinka supports many different boards. I've only tested raspberry pi.
#
# First you must decide whether to use hardware spi or software spi.
#
# Hardware SPI
#
# - faster
# - requires 3 specific GPIO pins be used on rpis
# - no pins are listed in this config file
#
# Software SPI
#
# - slower (which will not matter for reading a thermocouple
# - can use any GPIO pins
# - pins must be specified in this config file

#######################################
# SPI pins if you choose Hardware SPI #
#######################################
# On the raspberry pi, you MUST use predefined
# pins for HW SPI. In the case of the adafruit-31855, only 3 pins are used:
#
#    SPI0_SCLK = BCM pin 11 = CLK on the adafruit-31855
#    SPI0_MOSI = BCM pin 10 = not connected
#    SPI0_MISO = BCM pin 9  = D0 on the adafruit-31855
#
# plus a GPIO output to connect to CS. You can use any GPIO pin you want.
# I chose gpio pin 5:
#
#    GPIO5    = BCM pin 5   = CS on the adafruit-31855
#
# Note that NO pins are configured in this file for hardware spi

#######################################
# SPI pins if you choose software spi #
#######################################
# For software SPI, you can choose any GPIO pins you like.
# You must connect clock, mosi, miso and cs each to a GPIO pin
# and configure them below based on your connections.

#######################################
# SPI is Autoconfigured !!!
#######################################
# whether you choose HW or SW spi, it is autodetected. If you list the PINs
# below, software spi is assumed.

#######################################
# Output to control the relay
#######################################
# A single GPIO pin is used to control a relay which controls the kiln.
# I use GPIO pin 23.

try:
    import board

    spi_sclk = board.D17  # spi clock
    spi_miso = board.D27  # spi Microcomputer In Serial Out
    spi_cs = board.D22  # spi Chip Select
    spi_mosi = board.D10  # spi Microcomputer Out Serial In (not connected)
    gpio_heat = board.D23  # output that controls relay
    gpio_heat_invert = False  # invert the output state
except (NotImplementedError, AttributeError):
    print("not running on blinka recognized board, probably a simulation")

#######################################
### Thermocouple breakout boards
#######################################
# There are only two breakoutboards supported.
#   max31855 - only supports type K thermocouples
#   max31856 - supports many thermocouples
max31855 = 1
max31856 = 0
# uncomment these two lines if using MAX-31856
import adafruit_max31856

thermocouple_type = adafruit_max31856.ThermocoupleType.K

# here are the possible max-31856 thermocouple types
#   ThermocoupleType.B
#   ThermocoupleType.E
#   ThermocoupleType.J
#   ThermocoupleType.K
#   ThermocoupleType.N
#   ThermocoupleType.R
#   ThermocoupleType.S
#   ThermocoupleType.T

########################################################################
#
# If your kiln is above the starting temperature of the schedule when you
# click the Start button... skip ahead and begin at the first point in
# the schedule matching the current kiln temperature.
seek_start = True

########################################################################
#
# duty cycle of the entire system in seconds
#
# Every N seconds a decision is made about switching the relay[s]
# on & off and for how long. The thermocouple is read
# temperature_average_samples times during and the median value is used.
sensor_time_wait = 2


########################################################################
#
#   PID parameters
#
# These parameters control kiln temperature change. These settings work
# well with the simulated oven. You must tune them to work well with
# your specific kiln. Note that the integral pid_ki is
# inverted so that a smaller number means more integral action.
pid_kp = 4.112
pid_ki = 32.972
pid_kd = 139.384


########################################################################
#
#   Simulation parameters
simulate = True
sim_t_env = 65  # deg
sim_c_heat = 500.0  # J/K  heat capacity of heat element
sim_c_oven = 5000.0  # J/K  heat capacity of oven
sim_p_heat = 5450.0  # W    heating power of oven
sim_R_o_nocool = 0.5  # K/W  thermal resistance oven -> environment
sim_R_ho_noair = 0.1  # K/W  thermal resistance heat element -> oven

# if you want simulations to happen faster than real time, this can be
# set as high as 1000 to speed simulations up by 1000 times.
sim_speedup_factor = 1


########################################################################
#
#   Time and Temperature parameters
#
# If you change the temp_scale, all settings in this file are assumed to
# be in that scale.
#
# The server always works internally in celsius. settings in this file
# (temperatures and temperature deltas like emergency_shutoff_temp,
# throttle_below_temp, pid_control_window, thermocouple_offset, sim_t_env)
# are written in the display scale above and converted to celsius
# internally. all values sent to clients via the api, websockets, or
# logging are converted back to the display scale.
temp_scale = "f"  # c = Celsius | f = Fahrenheit - Unit to display
time_scale_slope = "h"  # s = Seconds | m = Minutes | h = Hours - Slope displayed in temp_scale per time_scale_slope
time_scale_profile = (
    "m"  # s = Seconds | m = Minutes | h = Hours - Enter and view target time in time_scale_profile
)

# emergency shutoff the profile if this temp is reached or exceeded.
# This just shuts off the profile. If your SSR is working, your kiln will
# naturally cool off. If your SSR has failed/shorted/closed circuit, this
# means your kiln receives full power until your house burns down.
# this should not replace you watching your kiln or use of a kiln-sitter
emergency_shutoff_temp = 2264  # cone 7

# emergency shutoff if the kiln cannot heat fast enough. if the target
# temperature is rising but the kiln fails to heat at this rate over a
# rolling window of emergency_heat_rate_window minutes, the profile is
# aborted. this can mean a failed heating element or a relay stuck open.
# it is only evaluated while the profile demands heating, so soaks and
# cooling segments are ignored. rates are in display degrees per hour.
# set emergency_heat_rate to 0 to disable this check.
emergency_heat_rate = 23  # degrees per hour (display scale)
emergency_heat_rate_window = 22.5  # minutes

# emergency shutoff if the thermocouple has produced no valid reading for
# this many seconds. a failed read is counted as an error, but if the
# sensor thread stops or reads never succeed (for example after boot),
# nothing else notices and the controller keeps acting on an old or zero
# temperature. simulated sensors are never stale. set to 0 to disable.
emergency_stale_reading_seconds = 30

# the PID auto-tuner (web interface) drives the relay itself and is not
# covered by the emergency checks above, so it has its own limit: a tune
# (heating plus cooling) that runs longer than this many minutes is
# stopped and the relay is switched off.
tuner_max_minutes = 480

# If the current temperature is outside the pid control window,
# delay the schedule until it does back inside. This allows for heating
# and cooling as fast as possible and not continuing until temp is reached.
kiln_must_catch_up = True

# This setting is required.
# This setting defines the window within which PID control occurs.
# Outside this window (N degrees below or above the current target)
# the elements are either 100% on because the kiln is too cold
# or 100% off because the kiln is too hot. No integral builds up
# outside the window. The bigger you make the window, the more
# integral you will accumulate. This should be a positive integer.
pid_control_window = 10  # degrees

# thermocouple offset
# If you put your thermocouple in ice water and it reads 36F, you can
# set set this offset to -4 to compensate.  This probably means you have a
# cheap thermocouple.  Invest in a better thermocouple.
thermocouple_offset = 0

# number of samples of temperature to take over each duty cycle.
# The larger the number, the more load on the board. K type
# thermocouples have a precision of about 1/2 degree C.
# The median of these samples is used for the temperature.
temperature_average_samples = 10

# Thermocouple AC frequency filtering - set to True if in a 50Hz locale, else leave at False for 60Hz locale
ac_freq_50hz = False

########################################################################
# Emergencies - or maybe not
########################################################################
# There are all kinds of emergencies that can happen including:
# - temperature is too high (emergency_shutoff_temp exceeded)
# - lost connection to thermocouple
# - unknown error with thermocouple
# - too many errors in a short period from thermocouple
# but in some cases, you might want to ignore a specific error, log it,
# and continue running your profile instead of having the process die.
#
# You should only set these to True if you experience a problem
# and WANT to ignore it to complete a firing.
ignore_temp_too_high = False
ignore_heat_rate_too_low = False
ignore_tc_lost_connection = False
ignore_tc_cold_junction_range_error = False
ignore_tc_range_error = False
ignore_tc_cold_junction_temp_high = False
ignore_tc_cold_junction_temp_low = False
ignore_tc_temp_high = False
ignore_tc_temp_low = False
ignore_tc_voltage_error = False
ignore_tc_short_errors = False
ignore_tc_unknown_error = False

# This overrides all possible thermocouple errors and prevents the
# process from exiting.
ignore_tc_too_many_errors = False

# Keep firing even when no valid temperature has been read for
# emergency_stale_reading_seconds. The controller is then blind.
ignore_tc_stale_reading = False

########################################################################
# alerts - detection thresholds for the web-configurable alert system
# (see the Alerts panel on the config tab). ids line up with the alert
# registry in lib/alerts.py. temperatures are in the display scale,
# deltas too; conversion happens where they are used.
#   cooled_safe        -> cooled_safe_temp
#   relay_stuck_on     -> relay_stuck_on_rise within relay_stuck_on_window
#   temp_implausible   -> temp_implausible_jump between two readings
#   tc_failure         -> tc_error_percent_limit
#   catch_up_stalled   -> catch_up_stalled_minutes
cooled_safe_temp = 150  # below this the kiln is safe to open
relay_stuck_on_rise = 25  # rise over the window while elements are off
relay_stuck_on_window = 10  # minutes
temp_implausible_jump = 50  # impossible change between two duty cycles
tc_error_percent_limit = 30  # percent of failed reads per window
catch_up_stalled_minutes = 15  # minutes behind schedule before alerting
alert_webhook_timeout = 10  # seconds before giving up on a webhook post

########################################################################
# automatic restarts - if you have a power brown-out and the raspberry pi
# reboots, this restarts your kiln where it left off in the firing profile.
# This only happens if power comes back before automatic_restart_window
# is exceeded (in minutes). The kiln-controller.py process must start
# automatically on boot-up for this to work.
# DO NOT put automatic_restart_state_file anywhere in /tmp. It could be
# cleaned up (deleted) by the OS on boot.
# The state file is written to disk every sensor_time_wait seconds (2s by default)
# and is written in the same directory as config.py.
automatic_restarts = True
automatic_restart_window = 15  # max minutes since power outage
automatic_restart_state_file = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "state.json")
)

########################################################################
# scheduled runs - start a firing at a specific date and time.
# schedules are persisted here so they survive a reboot.
# The kiln-controller.py process must be running for a schedule
# to fire. The scheduler checks every schedule_poll_interval seconds.
schedule_state_file = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "storage", "schedules.json")
)
schedule_poll_interval = 1  # seconds between schedule checks
# a scheduled run that is overdue by more than this many minutes (the
# controller was down, or the clock jumped) is skipped and raises the
# scheduled_run_missed alert instead of starting a firing nobody is
# expecting. 0 turns the limit off.
schedule_max_late = 60  # minutes
# a firing chained after another starts this many seconds after the
# firing it follows actually ends (not its nominal end, since catch-up
# can stretch a run past its profile duration).
schedule_chain_buffer = 60  # seconds

########################################################################
# alerts state - which alerts are enabled (the Alerts panel toggles).
# persisted here so choices survive a reboot. never rename an alert id;
# only add or retire them.
alerts_state_file = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "storage", "alerts.json")
)

########################################################################
# firing samples - every duty-cycle broadcast (see Oven.get_state) is
# appended to this sqlite db so a full firing survives in queryable
# form without relying on browser localStorage.
firing_db_file = os.path.abspath(os.path.join(os.path.dirname(__file__), "db", "firings.db"))
# max firings kept in the db. older firings (and their samples) are
# pruned at start-up on an isolated thread so the db does not grow
# without bound. set to 0 or a negative value to keep everything.
firing_db_max_firings = 10

########################################################################
# load kiln profiles from this directory
# created a repo where anyone can contribute profiles. The objective is
# to load profiles from this repository by default.
# See https://github.com/jbruce12000/kiln-profiles
kiln_profiles_directory = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "storage", "profiles")
)
# kiln_profiles_directory = os.path.abspath(os.path.join(os.path.dirname( __file__ ),'..','kiln-profiles','pottery'))

########################################################################
# community kiln profiles - the Schedules tab can browse, download, and
# share profiles with the shared kiln-profiles github repo.
# Downloading is public. Sharing forks the repo and opens a pull request,
# so it only needs the sharer's own github token (public_repo scope),
# entered in the Share box on the Schedules tab.
kiln_profiles_repo = "https://github.com/jbruce12000/kiln-profiles"
kiln_profiles_branch = "main"

# community schedules are listed from this index file (a json array with
# name/category/tags/description per profile) instead of walking the repo
# directory tree. the repo builds it into docs/schedules.json for github
# pages, so it stays cheap to fetch on every browse.
kiln_profiles_index_url = "https://jbruce12000.github.io/kiln-profiles/schedules.json"


########################################################################
# low temperature throttling of elements
# kiln elements have lots of power and tend to drastically overshoot
# at low temperatures. When under the set point and outside the PID
# control window and below throttle_below_temp, only throttle_percent
# of the elements are used max.
# To prevent throttling, set throttle_percent to 100.
throttle_below_temp = 300
throttle_percent = 20

########################################################################
# mqtt telemetry - publish the oven state to an mqtt broker on every
# sensor read. Leave all of these commented out to disable mqtt.
# Uncomment and set mqtt_enable to True to turn it on.
# Requires paho-mqtt (listed in pyproject.toml).
# mqtt_enable = False
# mqtt_host = "localhost"
# mqtt_port = 1883
# mqtt_user = None
# mqtt_pass = None
# mqtt_topic = "kiln/sensor"
# mqtt_kiln_name = "my-kiln"
