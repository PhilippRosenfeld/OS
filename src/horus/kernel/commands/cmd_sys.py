from horus.apps.netman.screen import NetmanWindow
from horus.apps.window_manager import running_app
from horus.display.colors import NAMED_COLORS
from horus.filesystem.disk_usage import drive_used_kb
from horus.hardware.cooling_system import COOLING_TEMPERATURE_CEILING_CELSIUS
from horus.hardware.cpu import OVERCLOCK_MIN, OVERCLOCK_STEP
from horus.hardware.ram import DEFAULT_RAM_TIMINGS, RAM_OVERCLOCK_STEP, RAM_TIMINGS
from horus.hardware.spec import POWER_DAEMON, THERMAL_DAEMON, HardwareSpec
from horus.kernel.commands.command_parser import CommandArgumentParser, CommandParseError
from horus.kernel.registry import command
from horus.processes.memory import MemoryManager
from horus.processes.process_view import format_system_summary
from horus.processes.scheduler import CpuScheduler
from horus.story.progress import BOOT_DISKS, BootProgress
from horus.ui.screens.cpu_screen import CoreView, CpuScreen
from horus.ui.screens.detail_screen import DetailScreen, StatusBarInfo, UsageBar
from horus.ui.screens.hardware_screen import HardwareScreen, HardwareTile
from horus.ui.screens.network_screen import NetworkScreen
from horus.ui.screens.ram_screen import ModuleView, RamScreen
from horus.ui.screens.settings_screen import SettingOption

# One (mutually exclusive) flag per hardware tile, so e.g. 'sys -c' jumps
# straight to the Cooling detail screen instead of opening the overview and
# navigating to it by hand. Letters chosen to avoid clashing with each other
# case-sensitively (-C is CPU, -c is Cooling).
_TILE_FLAGS = {
    "cpu": ("-C", "--cpu"),
    "ram": ("-r", "--ram"),
    "storage": ("-s", "--storage"),
    "power": ("-p", "--power"),
    "cooling": ("-c", "--cooling"),
    "network": ("-n", "--network"),
}


def _build_sys_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="sys", add_help=True,
                                    description="Show a hardware overview, or jump straight to one component's detail screen")
    group = parser.add_mutually_exclusive_group()
    for name, (short, long) in _TILE_FLAGS.items():
        group.add_argument(short, long, dest=name, action="store_true", help=f"Open the {name.capitalize()} detail screen directly")
    return parser


_sys_parser = _build_sys_parser()


def _daemon_running(ctx, name: str) -> bool:
    """Whether the daemon `name` runs -- without a process table (nothing
    to ask) it counts as running."""
    table = ctx.process_table
    return table is None or table.get_process_by_name(name) is not None


def _daemon_line(name: str, running: bool, stopped_note: str = "") -> str:
    return f"{name}: running" if running else f"{name}: stopped{stopped_note}"


def _needs_daemon(options: list[SettingOption], running) -> list[SettingOption]:
    """The same options, but locked while `running()` is False: Left/Right
    do nothing and the value says so -- like netman's changes need netd."""
    def guarded(action):
        return (lambda: action() if running() else None) if action is not None else None

    def shown(get_value):
        return lambda: get_value() if running() else f"{get_value()} (locked)"

    return [SettingOption(option.label, get_value=shown(option.get_value) if option.get_value else None,
                          on_left=guarded(option.on_left), on_right=guarded(option.on_right),
                          on_select=guarded(option.on_select))
            for option in options]


def _cpu_detail_lines(hardware, table) -> list[str]:
    cpus = hardware.installed_cpus()
    used_cpu = table.used_cpu_mhz()
    total_cpu = table.total_cpu_mhz
    cpu_percent = (used_cpu / total_cpu * 100) if total_cpu else 0.0
    cores = hardware.installed_cores()
    enabled = sum(core.enabled for _, core in cores)
    lines = [
        hardware.cpu_name,
        f"Manufacturer: {cpus[0].manufacturer}" if cpus else "Manufacturer: -",
        f"Cores: {enabled}/{len(cores)} enabled",
        f"Clock: {hardware.cpu_mhz} MHz" + (f" -> {cpus[0].effective_mhz:.0f} MHz (OC)" if cpus and cpus[0].overclock > 1.0 else ""),
        f"Power range: {cpus[0].power_usage_watts_min}-{cpus[0].power_usage_watts_max} W" if cpus else "Power range: -",
        f"Load: {used_cpu:.0f}/{total_cpu:.0f} MHz ({cpu_percent:.1f}%)",
        f"Current draw: {sum(cpu.calc_current_power_usage() for cpu in cpus):.0f} W",
    ]
    return lines


def _cpu_core_views(hardware, table) -> list[CoreView]:
    """One CoreView per installed core (system-wide numbering, 1-based
    labels), naming the process a working core is busy with."""
    views = []
    for number, (_, core) in enumerate(hardware.installed_cores()):
        proc = table.get_process(core.current_pid) if core.current_pid is not None else None
        views.append(CoreView(f"Core {number + 1}", core.state,
                              f"{proc.name} ({proc.pid})" if proc is not None else None,
                              history=tuple(core.history)))
    return views


def _cpu_scheduler(ctx, hardware, table) -> CpuScheduler:
    """The running scheduler if there is one, otherwise a local (unstarted)
    one -- its set_core_enabled/set_overclock work the same either way."""
    if ctx.cpu_scheduler is not None:
        return ctx.cpu_scheduler
    return CpuScheduler(table, hardware)


def _cpu_options(hardware, scheduler) -> list[SettingOption]:
    """CPU-wide knobs for the CPU screen's options box."""
    def overclock() -> float:
        cpus = hardware.installed_cpus()
        return cpus[0].overclock if cpus else OVERCLOCK_MIN

    return [
        SettingOption("Overclock all cores",
                      get_value=lambda: f"{overclock() * 100:.0f}%",
                      on_left=lambda: scheduler.set_overclock(overclock() - OVERCLOCK_STEP),
                      on_right=lambda: scheduler.set_overclock(overclock() + OVERCLOCK_STEP)),
    ]


def _push_cpu_screen(ctx, hardware, table) -> None:
    scheduler = _cpu_scheduler(ctx, hardware, table)

    def toggle_core(index: int) -> None:
        cores = hardware.installed_cores()
        if index < len(cores):
            scheduler.set_core_enabled(index, not cores[index][1].enabled)

    ctx.screens.push(CpuScreen(ctx.screen, ctx.screens, "CPU",
                               info_fn=lambda: _cpu_detail_lines(hardware, table),
                               cores_fn=lambda: _cpu_core_views(hardware, table),
                               on_toggle_core=toggle_core,
                               options=_cpu_options(hardware, scheduler)))


def _ram_detail_lines(hardware, table, memory=None) -> list[str]:
    """RAM info -- with a MemoryManager running, what's actually resident
    in RAM, what's swapped out and how stable the settings are."""
    ram_sticks = hardware.installed_ram()
    enabled = sum(ram.enabled for ram in ram_sticks)
    if memory is not None:
        used_mem, total_mem = memory.used_kb, memory.total_kb
    else:
        used_mem, total_mem = table.used_mem_kb(), table.total_memory_kb
    mem_percent = (used_mem / total_mem * 100) if total_mem else 0.0
    lines = [
        f"Modules: {enabled}/{hardware.memory_count} x {hardware.memory_kb}",
        f"Manufacturer: {ram_sticks[0].manufacturer}" if ram_sticks else "Manufacturer: -",
        f"Used: {used_mem}/{total_mem} KB",
    ]
    if memory is not None:
        lines += [
            f"Swap: {memory.swap_used_kb}/{memory.swap_kb} KB",
            f"Speed: {hardware.memory_speed_factor() * 100:.0f}%",
            f"Errors: {memory.error_count}",
            f"OOM kills: {memory.oom_kills}",
        ]
    else:
        lines.append(f"Load: {mem_percent:.1f}%")
    lines.append(f"Current draw: {sum(ram.calc_current_power_usage() for ram in ram_sticks):.0f} W")
    return lines


def _memory_manager(ctx, hardware, table):
    """The running MemoryManager if there is one, otherwise a local
    (unstarted) one -- enough to lay out and display the memory."""
    if ctx.memory_manager is not None:
        return ctx.memory_manager
    memory = MemoryManager(table, hardware, events=ctx.events, fs=ctx.fs)
    memory.tick(0.0)
    return memory


def _ram_module_views(hardware, memory) -> list[ModuleView]:
    """One ModuleView per installed module, labelled by its slot."""
    views = []
    for slot in hardware.motherboard.ram_slots:
        for ram in slot.supported_ram_types:
            views.append(ModuleView(slot.name, ram.size, ram.enabled, ram.load * 100))
    return views


def _ram_options(hardware, memory) -> list[SettingOption]:
    """Memory-wide knobs: clock and timings, applied to every module."""
    timings = list(RAM_TIMINGS)

    def modules():
        return hardware.installed_ram()

    def clock() -> float:
        return modules()[0].overclock if modules() else 1.0

    def set_clock(value: float) -> None:
        for ram in modules():
            ram.set_overclock(value)

    def current_timings() -> str:
        return modules()[0].timings if modules() else DEFAULT_RAM_TIMINGS

    def step_timings(delta: int) -> None:
        new = timings[(timings.index(current_timings()) + delta) % len(timings)]
        for ram in modules():
            ram.timings = new

    return [
        SettingOption("Clock", get_value=lambda: f"{clock() * 100:.0f}%",
                      on_left=lambda: set_clock(clock() - RAM_OVERCLOCK_STEP),
                      on_right=lambda: set_clock(clock() + RAM_OVERCLOCK_STEP)),
        SettingOption("Timings", get_value=current_timings,
                      on_left=lambda: step_timings(-1), on_right=lambda: step_timings(1)),
    ]


def _push_ram_screen(ctx, hardware, table) -> None:
    memory = _memory_manager(ctx, hardware, table)

    def toggle_module(index: int) -> None:
        modules = hardware.installed_ram()
        if index < len(modules):
            memory.module_set_enabled(index, not modules[index].enabled)

    ctx.screens.push(RamScreen(ctx.screen, ctx.screens, "RAM",
                               info_fn=lambda: _ram_detail_lines(hardware, table, memory),
                               history_fn=memory.history.values,
                               map_fn=memory.page_map,
                               names_fn=lambda: {proc.pid: proc.name for proc in table.list_processes()},
                               modules_fn=lambda: _ram_module_views(hardware, memory),
                               on_toggle_module=toggle_module,
                               options=_ram_options(hardware, memory),
                               swapped_fn=lambda: [(proc.name, proc.swapped_kb) for proc in table.list_processes()
                                                   if proc.swapped_kb]))


def _storage_detail_lines(hardware) -> list[str]:
    drives = hardware.installed_storage()
    if not drives:
        return ["No drives detected."]
    lines = []
    for drive in drives:
        if lines:
            lines.append("")
        lines.extend([
            drive.name,
            f"Manufacturer: {drive.manufacturer}",
            f"Size: {drive.size} KB",
        ])
    # summed across every drive, instead of a per-drive power range
    current_draw = sum(drive.calc_current_power_usage() for drive in drives)
    max_draw = sum(drive.power_usage_watts for drive in drives)
    lines.extend(["", f"Draw: {current_draw}/{max_draw} W"])
    return lines


def _storage_usage(hardware, fs) -> list[UsageBar]:
    """One usage bar per installed drive for the Storage detail screen's
    top-right box -- each filled by the VFS files under that drive's own
    mount point (see filesystem.disk_usage). Below each bar: the drive's
    current read/write throughput and power draw (see
    HardwareSpec._sync_component_load_from_process_table)."""
    drives = hardware.installed_storage()
    used = drive_used_kb(fs, drives)
    return [UsageBar(f"{drive.name} ({drive.mount_point or 'not mounted'})", used_kb, drive.size,
                     unit="KB", sprite="disk",
                     details=[f"Read: {drive.read_kbps:4.0f}/{drive.read_speed_kbps} KB/s   "
                              f"Write: {drive.write_kbps:4.0f}/{drive.write_speed_kbps} KB/s   "
                              f"Draw: {drive.calc_current_power_usage()}/{drive.power_usage_watts} W"])
            for drive, used_kb in zip(drives, used)]


_BOOT_DEVICE_COL_WIDTH = 30  # per disk column in the Devices box -- fits "Baphomet ..... SUCCESSFUL" plus a gap


def _storage_devices_lines(boot_progress) -> list[str]:
    """External devices, then the disks the boot sequence connects (see
    BOOT_DISKS) side by side, one column each: the disk's name, and below
    it each of its partitions as SUCCESSFUL or FAILED (the boot screen's
    OK/FAILED for the same id)."""
    boot_disk = boot_progress.latest_ok_disk()
    columns = []
    for disk_number, (disk_name, partitions) in enumerate(BOOT_DISKS, start=1):
        marker = " (boot)" if disk_number == boot_disk else ""
        column = [f"{disk_name}{marker}"]
        for partition_number, partition in enumerate(partitions, start=1):
            ok = boot_progress.status(f"disk{disk_number}_{partition_number}") == "OK"
            column.append(f"  {partition + ' ':.<14} {'SUCCESSFUL' if ok else 'FAILED'}")
        columns.append(column)

    lines = ["External:", "  No external devices.", "", "Boot devices:"]
    for row in range(max(len(column) for column in columns)):
        cells = [column[row] if row < len(column) else "" for column in columns]
        lines.append("  " + "".join(cell.ljust(_BOOT_DEVICE_COL_WIDTH) for cell in cells).rstrip())
    return lines


def _power_detail_lines(hardware, powerd_running: bool = True) -> list[str]:
    psu_unit = hardware.power_supply_unit
    total_draw = hardware.calculate_total_power_usage()
    lines = [
        _daemon_line(POWER_DAEMON, powerd_running, " (budget unwatched)"),
        "---",
        psu_unit.name,
        f"Manufacturer: {psu_unit.manufacturer}",
        f"Rated output: {psu_unit.power_output_watts} W",
        "",
        f"Current total draw: {total_draw:.0f} W",
        f"Headroom: {psu_unit.power_output_watts - total_draw:.0f} W",
    ]
    return lines


def _power_status(hardware, powerd_running: bool = True) -> StatusBarInfo:
    """Blinks while over budget, same treatment as Cooling's warning
    state -- steady OK otherwise. Without powerd nobody watches the budget,
    which blinks too."""
    if not powerd_running:
        return StatusBarInfo("Status: POWERD STOPPED", blink=True)
    psu_unit = hardware.power_supply_unit
    over_budget = hardware.calculate_total_power_usage() > psu_unit.power_output_watts
    if over_budget:
        return StatusBarInfo("Status: OVER BUDGET", blink=True)
    return StatusBarInfo("Status: OK")


def _power_draws(hardware) -> dict[str, float]:
    """Current draw per component category, shared by the Power detail
    screen's text breakdown and its bar chart (see _power_breakdown_lines/
    _power_breakdown_chart below) so the two can never drift apart --
    matches what calculate_total_power_usage() sums."""
    motherboard = hardware.motherboard
    return {
        "CPU": sum(cpu.calc_current_power_usage() for cpu in hardware.installed_cpus()),
        "RAM": sum(ram.calc_current_power_usage() for ram in hardware.installed_ram()),
        "Storage": sum(drive.calc_current_power_usage() for drive in hardware.installed_storage()),
        "Network": sum(iface.power_usage_watts for iface in motherboard.network_interfaces),
        "Cooling": motherboard.cooling_system.calc_current_power_usage(),
        "Board": motherboard.power_usage_watts,
    }


def _power_breakdown_lines(hardware) -> list[str]:
    """Who draws how much, shown along the left half of the box under the
    power history graph (see DetailScreen's `breakdown_fn`) -- one line per
    component category."""
    lines = [f"{label + ':':<11}{draw:.0f} W" for label, draw in _power_draws(hardware).items()]
    lines.append("---")
    lines.append(f"{'Total:':<11}{hardware.calculate_total_power_usage():.0f} W")
    return lines


def _power_breakdown_chart(hardware) -> list[tuple[str, float]]:
    """Same draws as _power_breakdown_lines, visualized as bars on the
    breakdown box's right half (see DetailScreen's `breakdown_chart_fn`) --
    labels trimmed to fit the narrow per-bar columns that leaves."""
    return [(label[:3], draw) for label, draw in _power_draws(hardware).items()]


def _cooling_status(hardware, thermald_running: bool = True) -> StatusBarInfo:
    """Deactivated never lights up (nothing to warn about), a warning-level
    temperature blinks to draw attention, and critical/OK stay lit steady.
    A stopped thermald (the cooling runs unregulated) blinks as well --
    only a critical temperature is more important."""
    cooling_system = hardware.motherboard.cooling_system
    if not cooling_system.active:
        return StatusBarInfo("Status: INACTIVE", lit=False)
    if hardware.temperature_celsius >= hardware.critical_temperature:
        return StatusBarInfo("Status: CRITICAL")
    if not thermald_running:
        return StatusBarInfo("Status: THERMALD STOPPED", blink=True)
    if hardware.temperature_celsius >= hardware.warning_temperature:
        return StatusBarInfo("Status: WARNING", blink=True)
    return StatusBarInfo("Status: OK")


def _cooling_detail_lines(hardware, thermald_running: bool = True) -> list[str]:
    """Short lines -- the left box is only half the screen wide, and what a
    line says too long is cut off. The warning temperature and the maximum
    cooling factor are not repeated here: the options box beside it shows
    them live. The cooling power has a box of its own (see _cooling_power_box)."""
    cooling_system = hardware.motherboard.cooling_system
    lines = [
        _daemon_line(THERMAL_DAEMON, thermald_running, " (unregulated)"),
        "---",
        cooling_system.name,
        f"Manufacturer: {cooling_system.manufacturer}",
        f"Coolant: {cooling_system.coolant_type.value} ({cooling_system.coolant_amount}%)",
        "---",
        f"Current draw: {cooling_system.calc_current_power_usage():.0f}/{cooling_system.power_usage_watts_max} W",
        f"System temp.: {hardware.temperature_celsius:.1f} C",
        f"Maximum temp.: {hardware.critical_temperature:.1f} C",
        f"Environment: {cooling_system.env_temperature_celsius:.1f} C",
    ]
    return lines


def _cooling_power_box(hardware) -> str:
    """What the cooling delivers right now, for the box above the status bar."""
    return f"{hardware.motherboard.cooling_system.calculate_cooling_power():.1f} W"


def _cooling_options(hardware) -> list[SettingOption]:
    """Live-tunable knobs shown in the Cooling detail screen's top-right box
    (see DetailScreen's `options`) -- each edit mutates the real hardware
    state directly, so it immediately feeds into the next power/temperature
    tick, same as if these values had been their defaults all along."""
    cooling_system = hardware.motherboard.cooling_system

    def adjust_max_cooling_temperature(delta: float) -> None:
        cooling_system.max_cooling_temperature_celsius = min(
            COOLING_TEMPERATURE_CEILING_CELSIUS, max(0.0, cooling_system.max_cooling_temperature_celsius + delta))

    def adjust_max_power_draw(delta: int) -> None:
        cooling_system.power_usage_watts_max = max(10, cooling_system.power_usage_watts_max + delta)

    def adjust_warning_temperature(delta: float) -> None:
        hardware.warning_temperature = max(
            0.0, min(hardware.critical_temperature - 1.0, hardware.warning_temperature + delta))

    def toggle_active() -> None:
        cooling_system.active = not cooling_system.active

    return [
        SettingOption("Maximum cooling factor at",
                      get_value=lambda: f"{cooling_system.max_cooling_temperature_celsius:.0f} C",
                      on_left=lambda: adjust_max_cooling_temperature(-5.0),
                      on_right=lambda: adjust_max_cooling_temperature(5.0)),
        SettingOption("Maximum power draw",
                      get_value=lambda: f"{cooling_system.power_usage_watts_max} W",
                      on_left=lambda: adjust_max_power_draw(-10),
                      on_right=lambda: adjust_max_power_draw(10)),
        SettingOption("Warning temperature",
                      get_value=lambda: f"{hardware.warning_temperature:.0f} C",
                      on_left=lambda: adjust_warning_temperature(-5.0),
                      on_right=lambda: adjust_warning_temperature(5.0)),
        SettingOption("Status",
                      get_value=lambda: "Active" if cooling_system.active else "Inactive",
                      on_left=toggle_active, on_right=toggle_active),
    ]


def _network_detail_lines(hardware, netd, port_table=None) -> list[str]:
    """The netd, its gateway and the open connections, then every
    interface's configuration."""
    connections = port_table.connections() if port_table is not None else []
    lines = [
        f"netd: {'running' if netd is not None and netd.is_running() else 'stopped'}",
        f"Gateway: {(netd.gateway if netd is not None else None) or '-'}",
        f"Connections: {len(connections)}",
    ]
    if netd is not None:
        firewall = netd.firewall
        count = len(firewall.rules)
        state = "active" if count or firewall.policy != "allow" else "inactive"
        lines.insert(2, f"Firewall: {state}, {count} {'rule' if count == 1 else 'rules'}")
    lines.extend(f"  {c.protocol} :{c.source_port} -> {c.dest_ip}:{c.dest_port}" for c in connections)
    interfaces = hardware.motherboard.network_interfaces
    if not interfaces:
        return lines + ["", "No network interfaces."]
    for iface in interfaces:
        lines.extend([
            "---",
            f"{iface.name} ({'UP' if iface.enabled else 'DOWN'})",
            f"MAC: {iface.mac_address}",
            f"IP: {iface.ip_address}/{iface.netmask_length}",
            f"Network: {iface.network}",
            f"Manufacturer: {iface.manufacturer}",
            f"Latency: {iface.latency_ms:.0f} ms   Loss: {iface.packet_loss_percentage:.0f}%",
            f"Power: {iface.power_usage_watts} W",
        ])
    return lines


def _network_status(hardware, netd) -> StatusBarInfo:
    """A stopped netd blinks -- nothing can be (re)configured without it --
    and with every interface down the machine is steadily OFFLINE."""
    if netd is None or not netd.is_running():
        return StatusBarInfo("Status: NETD STOPPED", blink=True)
    if not any(iface.enabled for iface in hardware.motherboard.network_interfaces):
        return StatusBarInfo("Status: OFFLINE")
    return StatusBarInfo("Status: ONLINE")


def _network_usage(hardware) -> list[UsageBar]:
    """One bar per interface: the download traffic against its link speed,
    the upload traffic and link quality underneath (see
    HardwareSpec._sync_component_load_from_process_table)."""
    bars = []
    for iface in hardware.motherboard.network_interfaces:
        down, up = iface.link_speed_down_mbps, iface.link_speed_up_mbps
        bars.append(UsageBar(f"{iface.name} ({'UP' if iface.enabled else 'DOWN'}) down",
                             iface.load_down * down, down, unit="Mbps",
                             details=[f"Up: {iface.load_up * up:.1f}/{up} Mbps   "
                                      f"Latency: {iface.latency_ms:.0f} ms   "
                                      f"Loss: {iface.packet_loss_percentage:.0f}%"]))
    return bars


def _one_font_size_smaller(ctx) -> float:
    """The scale from the current font size to the next smaller one (font
    sizes step in 8x16 multiples, see the settings menu) -- 1.0, i.e. the
    same size, without a window or below the smallest step."""
    if ctx.window is None:
        return 1.0
    steps = round(ctx.window.char_width / 8)
    return (steps - 1) / steps if steps > 1 else 1.0


def _push_network_screen(ctx, hardware) -> None:
    """The Network panel, with the running netman (or a new one) in its
    box -- the same program and process 'netman' shows in its window, one
    font size smaller than the panel."""
    ctx.screens.push(NetworkScreen(ctx.screen, "Network",
                                   lambda: _network_detail_lines(hardware, ctx.netd, ctx.port_table), ctx.screens,
                                   status_fn=lambda: _network_status(hardware, ctx.netd),
                                   usage_fn=lambda: _network_usage(hardware),
                                   app_fn=lambda: running_app(ctx, "netman", lambda: NetmanWindow(ctx)),
                                   app_font_scale=_one_font_size_smaller(ctx)))


def _push_detail_screen(ctx, title: str, lines_fn, history_fn=None, history_title: str = "History",
                         history_y_label: str = "Value", history_unit: str = "", history_markers_fn=None,
                         options: list[SettingOption] | None = None, status_fn=None,
                         gauge_fn=None, gauge_title: str = "",
                         breakdown_fn=None, breakdown_title: str = "Breakdown", breakdown_chart_fn=None,
                         usage_fn=None, usage_title: str = "Usage",
                         devices_fn=None, devices_title: str = "Devices") -> None:
    """Opens a live-refreshing DetailScreen for one component --
    `lines_fn` is called both now (initial render) and again on every
    refresh tick, so it must stay cheap and side-effect free. `history_fn`,
    if given, is the same idea for a MetricHistory.values()-shaped line
    graph (see DetailScreen) instead of a second text panel. `options`, if
    given, fills the graph's otherwise-empty top-right box with live-tunable
    settings (see DetailScreen). `status_fn`, if given, is pinned to its own
    bar at the bottom of the left panel instead of scrolling with `lines`;
    `gauge_fn` puts one value in a box of its own right above it.
    `breakdown_fn`, if given, switches to the full-width-bottom layout
    instead (see DetailScreen) -- not meant to be combined with options/
    status_fn, no panel needs both yet. `breakdown_chart_fn`, if given
    alongside it, adds a bar chart of the same data next to the text.
    `usage_fn`/`devices_fn`, if given, switch to the usage-bars layout
    instead (see DetailScreen)."""
    ctx.screens.push(DetailScreen(ctx.screen, title, lines_fn(), ctx.screens, refresh=lines_fn,
                                   history_fn=history_fn, history_title=history_title,
                                   history_y_label=history_y_label, history_unit=history_unit,
                                   history_markers_fn=history_markers_fn,
                                   options=options, status_fn=status_fn,
                                   gauge_fn=gauge_fn, gauge_title=gauge_title,
                                   breakdown_fn=breakdown_fn, breakdown_title=breakdown_title,
                                   breakdown_chart_fn=breakdown_chart_fn,
                                   usage_fn=usage_fn, usage_title=usage_title,
                                   devices_fn=devices_fn, devices_title=devices_title))


# What the overview's badges say: a green A for active, an amber I for inactive, an amber OB for a
# power supply that is over budget and an amber MD (missing daemon) while the service that controls
# the part is not running -- MD wins over the others, nothing watches the part then.
_ACTIVE = ("A", NAMED_COLORS["green"])
_INACTIVE = ("I", NAMED_COLORS["amber"])
_OVER_BUDGET = ("OB", NAMED_COLORS["amber"])
_MISSING_DAEMON = ("MD", NAMED_COLORS["amber"])


def _build_hardware_screen(ctx) -> tuple[HardwareScreen, dict[str, HardwareTile]]:
    """Assembles the hardware overview from live data: HardwareSpec for the
    machine's static specs, ProcessTable for how much of its CPU/RAM budget
    is currently in use. Storage shows the installed drives' specs, same as
    Network -- it just has no live usage percentage the way CPU/RAM do,
    since there's no I/O simulation to derive one from.

    CPU/RAM load (and, downstream, PSU draw) can change every tick, so
    those tiles -- and the Overview summary at the top -- are kept current
    the same way TopScreen keeps `top` live: refresh() below re-derives
    their `.lines` from `table`/`hardware` on every HardwareScreen tick,
    not just once at push time.

    Each tile's on_select opens the matching DetailScreen (see
    _push_detail_screen) -- more room than a small tile has for details, and
    kept just as live via its own refresh callback. Returns the tiles
    keyed by the names in _TILE_FLAGS too, so sys() can jump straight to
    one of them (its on_select is exactly what Enter would trigger on it)."""
    hardware = ctx.hardware if ctx.hardware is not None else HardwareSpec()
    table = ctx.process_table
    boot_progress = ctx.boot_progress if ctx.boot_progress is not None else BootProgress()

    overview = HardwareTile("Overview")
    cpu = HardwareTile("CPU", on_select=lambda: _push_cpu_screen(ctx, hardware, table))
    ram = HardwareTile("RAM", on_select=lambda: _push_ram_screen(ctx, hardware, table))
    storage = HardwareTile("Storage", on_select=lambda: _push_detail_screen(
        ctx, "Storage", lambda: _storage_detail_lines(hardware),
        usage_fn=lambda: _storage_usage(hardware, ctx.fs), usage_title="Drives",
        devices_fn=lambda: _storage_devices_lines(boot_progress), devices_title="Devices"))
    external = HardwareTile("External")
    power = HardwareTile("Power", on_select=lambda: _push_detail_screen(
        ctx, "Power", lambda: _power_detail_lines(hardware, _daemon_running(ctx, POWER_DAEMON)),
        history_fn=lambda: hardware.power_history.values(),
        history_title="Power Draw History", history_y_label="Watts", history_unit="W",
        history_markers_fn=lambda: [0.0, hardware.power_supply_unit.power_output_watts],
        breakdown_fn=lambda: _power_breakdown_lines(hardware), breakdown_title="Power Draw Breakdown",
        breakdown_chart_fn=lambda: _power_breakdown_chart(hardware),
        status_fn=lambda: _power_status(hardware, _daemon_running(ctx, POWER_DAEMON))))
    cooling = HardwareTile("Cooling", on_select=lambda: _push_detail_screen(
        ctx, "Cooling", lambda: _cooling_detail_lines(hardware, _daemon_running(ctx, THERMAL_DAEMON)),
        history_fn=lambda: hardware.temperature_history.values(),
        history_title="Temperature History", history_y_label="Temp", history_unit="C",
        history_markers_fn=lambda: [hardware.motherboard.cooling_system.env_temperature_celsius,
                                     hardware.warning_temperature, hardware.critical_temperature],
        options=_needs_daemon(_cooling_options(hardware), lambda: _daemon_running(ctx, THERMAL_DAEMON)),
        status_fn=lambda: _cooling_status(hardware, _daemon_running(ctx, THERMAL_DAEMON)),
        gauge_fn=lambda: _cooling_power_box(hardware), gauge_title="Cooling power"))
    network = HardwareTile("Network", on_select=lambda: _push_network_screen(ctx, hardware))

    def refresh() -> None:
        overview.lines = [format_system_summary(table, hardware)]

        used_cpu = table.used_cpu_mhz()
        total_cpu = table.total_cpu_mhz
        cpu_percent = (used_cpu / total_cpu * 100) if total_cpu else 0.0
        cpu.lines = [
            hardware.cpu_name,
            f"{sum(core.enabled for _, core in hardware.installed_cores())}/{hardware.cpu_cores} core(s) @ {hardware.cpu_mhz} MHz",
            f"Load: {used_cpu:.0f}/{total_cpu} MHz ({cpu_percent:.1f}%)",
        ]

        memory = ctx.memory_manager
        used_mem = memory.used_kb if memory is not None else table.used_mem_kb()
        total_mem = memory.total_kb if memory is not None else table.total_memory_kb
        mem_percent = (used_mem / total_mem * 100) if total_mem else 0.0
        ram.lines = [
            f"{hardware.memory_count} x {hardware.memory_kb}",
            f"Total: {total_mem} KB",
            f"Used: {used_mem} KB ({mem_percent:.1f}%)",
        ]
        if memory is not None and memory.swap_used_kb:
            ram.lines.append(f"Swap: {memory.swap_used_kb} KB")

        drives = hardware.installed_storage()
        storage.lines = [f"{drive.name}: {drive.size} KB" for drive in drives] or ["No drives detected."]

        psu_unit = hardware.power_supply_unit
        if not _daemon_running(ctx, POWER_DAEMON):
            power.badge = _MISSING_DAEMON
        elif hardware.calculate_total_power_usage() > psu_unit.power_output_watts:
            power.badge = _OVER_BUDGET
        else:
            power.badge = _ACTIVE
        power.lines = [
            psu_unit.name,
            f"Output: {hardware.calculate_total_power_usage():.0f}/{psu_unit.power_output_watts} W",
            f"Headroom: {psu_unit.power_output_watts - hardware.calculate_total_power_usage():.0f} W",
        ]

        cooling_system = hardware.motherboard.cooling_system
        cooling.lines = [
            cooling_system.name,
            f"Cooling power: {cooling_system.calculate_cooling_power():.0f} W",
            f"Temp: {hardware.temperature_celsius:.1f}/{hardware.critical_temperature:.1f} C",
        ]
        if not _daemon_running(ctx, THERMAL_DAEMON):
            cooling.badge = _MISSING_DAEMON
        else:
            cooling.badge = _ACTIVE if cooling_system.active else _INACTIVE

        netd_stopped = ctx.netd is not None and not ctx.netd.is_running()
        network.lines = []
        for iface in hardware.motherboard.network_interfaces:
            network.lines += [
                f"{iface.name} ({'UP' if iface.enabled else 'DOWN'})",
                f"IP: {iface.ip_address}/{iface.netmask_length}",
                # no "Load:" -- the badge compartment leaves the tile 21 columns of text at the sys size
                f"{iface.load_down * iface.link_speed_down_mbps:.1f}/{iface.link_speed_down_mbps} Mbps "
                f"({iface.load_down * 100:.0f}%)",
            ]
        network.lines = network.lines or ["No network interfaces."]
        # nothing switches the network as a whole off, so with netd running it is always active
        network.badge = _MISSING_DAEMON if netd_stopped else _ACTIVE

    refresh()  # populate before the first render

    screen = HardwareScreen(ctx.screen, "System Overview", overview, cpu, ram, storage,
                             external, power, cooling, network, ctx.screens, refresh=refresh)
    tiles = {"cpu": cpu, "ram": ram, "storage": storage, "power": power, "cooling": cooling, "network": network}
    return screen, tiles


@command("sys", help_text="Show a hardware overview", category="system")
def sys(ctx, argv: list[str]) -> None:
    try:
        args = _sys_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    screen, tiles = _build_hardware_screen(ctx)
    ctx.screens.push(screen)

    for name, tile in tiles.items():
        if getattr(args, name):
            tile.on_select()
            break
