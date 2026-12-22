"""Map a DTS nested-dict tree to the SoC data model."""

import re
from typing import Dict, Any, Optional, List

from socc.model.soc import _flatten
from socc.model import (
    SoC,
    Regulator,
    Clock,
    ClockProvider,
    PowerTree,
    ClockTree,
    IRNode,
    ThermalZone,
    ThermalTrip,
)


def _get_int_prop(props: Dict[str, Any], key: str, default: int = 0) -> int:
    """Extract an integer property value from a props dict, handling list wrapping."""
    val = props.get(key, default)
    if isinstance(val, list) and val:
        val = val[0]
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


# dtc prints some of these as text; see _cells_from_text().
_NUMERIC_PROPERTY_RE = re.compile(
    r"reg|ranges|interrupts|interrupts-extended|interrupt-map"
    r"|.*-(microvolt|microamp|microwatt|microamp-hours|hz|frequency|rate|rates|kBps|mask)|.*-speed")
_CONTROL_CHARACTER_RE = re.compile(r"[\x01-\x1f]")


def _cells_from_text(name: str, value: Any) -> Any:
    """Undo dtc's guess that cells are text.

    A binary has no types, so dtc decompiles ``<800000>`` (bytes 00 0c 35 00)
    to ``"", "\\f5"`` and the reg of timer@40224000 in s32g2.dtsi to
    ``"@\"@", "", ...``.  Return the cells if the property is a number or if the
    text has control characters; otherwise return *value*, e.g. for the empty
    names in ``gpio-line-names``.  Unexpanded macros (``<BASE SIZE>``) are
    identifiers and stay as they are.
    """
    parts = [value] if isinstance(value, str) else value
    if (not isinstance(parts, list) or not all(isinstance(p, str) for p in parts)
            or (isinstance(value, list) and len(value) < 2)
            or all(p.isidentifier() or p.startswith("&") for p in parts)):
        return value
    text = "\0".join(parts) + "\0"
    if not (_NUMERIC_PROPERTY_RE.fullmatch(name) or _CONTROL_CHARACTER_RE.search(text)):
        return value
    raw = text.encode("latin-1", "replace")
    if len(raw) % 4:
        return value
    return [int.from_bytes(raw[i:i + 4], "big") for i in range(0, len(raw), 4)]


class DTSMapper:
    """Maps a DTS tree to the SoC data model."""
    
    def __init__(self, dts_tree: Dict[str, Any], soc_name: str = "unknown"):
        self.dts_tree = dts_tree
        self.soc_name = soc_name
        self.phandle_map: Dict[str, Dict[str, Any]] = {}  # label -> node
        self.numeric_phandle_map: Dict[int, Dict[str, Any]] = {}  # phandle int -> node
        self.power_tree = PowerTree()
        self.clock_tree = ClockTree()
        self.devices: Dict[str, IRNode] = {}
        self._regulator_names: Dict[int, str] = {}  # id(node) -> key in power_tree
        self.device_supplies: Dict[str, List[str]] = {}
        self.device_power_domains: Dict[str, List[str]] = {}
        self.device_clocks: Dict[str, List[str]] = {}
    
    def map(self) -> SoC:
        """Map the DTS tree to a SoC model."""
        # pass 0: restore the numbers of a decompiled DTB
        self._restore_cells(self.dts_tree)

        # pass 1: collect all nodes and build phandle map
        self._collect_phandles(self.dts_tree)
        
        # pass 2: extract regulators
        self._extract_power_nodes()
        
        # pass 3: extract clock providers and clocks
        self._extract_clock_nodes()
        
        # pass 4: extract device nodes
        self._extract_devices()

        # pass 4.5: link device supplies back to regulator consumer lists so
        # that is_orphaned() works correctly (PD-006)
        self._link_device_supplies()

        # pass 4.6: link device clocks back to provider output lists so
        # that orphaned-provider checks (CK-104) do not fire on used providers
        self._link_device_clocks()

        # pass 5: extract pinmux configuration
        pinmux_config = self._extract_pinmux()

        # pass 6: extract thermal zones
        thermal_zones = self._extract_thermal_zones()
        
        # build SoC object
        soc = SoC(
            name=self.soc_name,
            power_tree=self.power_tree,
            clock_tree=self.clock_tree,
            devices=self.devices,
            device_supplies=self.device_supplies,
            device_power_domains=self.device_power_domains,
            device_clocks=self.device_clocks,
            pinmux_config=pinmux_config,
            thermal_zones=thermal_zones,
        )
        self._index_nodes(soc)
        
        return soc

    def _may_be_elsewhere(self, ref: str) -> bool:
        return bool(self.dts_tree.get("plugin")) or ref in self.dts_tree.get("missing_refs", ())

    def _restore_cells(self, node: Dict[str, Any]) -> None:
        props = node.get("properties", {})
        for name, value in props.items():
            if value is not True:
                props[name] = _cells_from_text(name, value)
        for child in node.get("children", []):
            self._restore_cells(child)

    def _index_nodes(self, soc: SoC) -> None:
        """Fill ``soc.nodes`` / ``labels`` / ``phandles`` from the whole tree.

        ``soc.devices`` is a filtered view (no pinctrl groups, regulators,
        clocks or power controllers); rules that follow references need the
        unfiltered tree.
        """
        def visit(node: Dict[str, Any], path: str, parent: Optional[IRNode]) -> None:
            ir = IRNode(name=node.get("name", ""), path=path or "/",
                        properties=node.get("properties", {}), parent=parent,
                        source_line=node.get("line"))
            soc.nodes[ir.path] = ir
            if parent is not None:
                parent.children.append(ir)
            for label in node.get("labels", []):
                soc.labels.setdefault(label, ir.path)
            phandle = node.get("properties", {}).get("phandle")
            if isinstance(phandle, list):
                phandle = phandle[0] if phandle else None
            if isinstance(phandle, int):
                soc.phandles[phandle] = ir.path
            for child in node.get("children", []):
                if child.get("name", "").startswith("__"):
                    continue
                visit(child, f"{path}/{child.get('name', '')}", ir)

        # /__fixups__ marks a compiled overlay; /__*__ nodes are dtc metadata
        soc.is_overlay = bool(self.dts_tree.get("plugin")) or any(
            child.get("name") == "__fixups__"
            for top in self.dts_tree.get("children", [])
            for child in top.get("children", [])
        )
        soc.undefined = (*self.dts_tree.get("dangling", ()), *self.dts_tree.get("macros", ()))
        soc.missing_refs = frozenset(self.dts_tree.get("missing_refs", ()))
        soc.missing_includes = tuple(self.dts_tree.get("missing_includes", ()))
        for top in self.dts_tree.get("children", []):
            name = top.get("name", "")
            visit(top, "" if name == "/" else f"/{name}", None)
        soc.is_guest = any(
            _flatten(node.properties.get("compatible", "")) == ["pci-host-ecam-generic"]
            and node.parent is not None and node.parent.path == "/" and soc.is_enabled(node)
            for node in soc.nodes.values())

    def _extract_pinmux(self) -> Dict[str, str]:
        """Walk the DTS tree for pinmux/pinctrl groups and return {pin: function}."""
        pinmux: Dict[str, str] = {}

        def traverse(node: Dict[str, Any]) -> None:
            node_name = node.get("name", "")
            props = node.get("properties", {})
            # Detect pinctrl / iomux groups by common naming patterns
            if any(x in node_name.lower() for x in ["pinctrl", "iomux", "pmx", "pin-"]):
                # Extract pins property and function-value if present
                pins = props.get("pins") or props.get("rockchip,pins") or []
                function = props.get("function") or props.get("rockchip,function") or node_name
                if not isinstance(pins, list):
                    pins = [pins] if pins else []
                for pin in pins:
                    if isinstance(pin, str):
                        pinmux[pin] = str(function)
            # Also detect individual pin-N or pin@addr nodes
            if node_name.startswith("pin") and "function" in props:
                pin_id = props.get("pin", node_name)
                pinmux[str(pin_id)] = str(props["function"])
            for child in node.get("children", []):
                traverse(child)

        traverse(self.dts_tree)
        return pinmux

    def _extract_thermal_zones(self) -> Dict[str, "ThermalZone"]:
        """Walk the DTS tree for thermal-zones and extract trip points."""
        zones: Dict[str, ThermalZone] = {}

        def _parse_zone(zone_node: Dict[str, Any]) -> None:
            zone_name = zone_node.get("name", "unknown-thermal")
            props = zone_node.get("properties", {})
            zone = ThermalZone(
                name=zone_name,
                polling_delay=_get_int_prop(props, "polling-delay", 1_000),
                polling_delay_passive=_get_int_prop(props, "polling-delay-passive", 250),
                has_sensor=self._has_live_reference(props.get("thermal-sensors")),
            )
            # scan children for trips{} and cooling-maps{}
            for child in zone_node.get("children", []):
                child_name = child.get("name", "")
                if child_name == "trips":
                    for trip_node in child.get("children", []):
                        tprops = trip_node.get("properties", {})
                        temp_mc = _get_int_prop(tprops, "temperature", 0)
                        hyst_mc = _get_int_prop(tprops, "hysteresis", 2_000)
                        ttype = tprops.get("type", "passive")
                        if isinstance(ttype, list):
                            ttype = ttype[0] if ttype else "passive"
                        zone.trips.append(ThermalTrip(
                            name=trip_node.get("name", "trip"),
                            trip_type=str(ttype),
                            temperature=temp_mc,
                            hysteresis=hyst_mc,
                        ))
                elif child_name == "cooling-maps":
                    for cmap in child.get("children", []):
                        cprops = cmap.get("properties", {})
                        dev_ref = cprops.get("cooling-device", "")
                        if dev_ref:
                            zone.cooling_devices.append(str(dev_ref))
            zones[zone_name] = zone

        def traverse(node: Dict[str, Any]) -> None:
            name = node.get("name", "")
            if name == "thermal-zones":
                for zone_node in node.get("children", []):
                    _parse_zone(zone_node)
                return  # don't descend further inside thermal-zones
            for child in node.get("children", []):
                traverse(child)

        traverse(self.dts_tree)
        return zones

    def _has_live_reference(self, value: Any) -> bool:
        """True if *value* starts with a phandle that resolves."""
        while isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, str):
            return value in self.phandle_map or self._may_be_elsewhere(value)
        return type(value) is int and value in self.numeric_phandle_map

    def _collect_phandles(self, node: Dict[str, Any], path: str = "") -> None:
        """Walk the DTS tree to build the phandle -> node map."""
        if node.get("type") == "node":
            node_name = node.get("name", "")

            # use label as phandle key (symbolic references, e.g. &cru)
            for label in node.get("labels", []):
                self.phandle_map[f"&{label}"] = node
            if node_name != "/":
                path = f"{path}/{node_name}"
                self.phandle_map[f"&{{{path}}}"] = node

            # also build numeric phandle map for pre-compiled DTS where
            # &cru has been replaced with its numeric phandle value
            props = node.get("properties", {})
            phandle_val = props.get("phandle")
            if isinstance(phandle_val, list):
                phandle_val = phandle_val[0] if phandle_val else None
            if isinstance(phandle_val, int):
                self.numeric_phandle_map[phandle_val] = node

        # recurse into children
        for child in node.get("children", []):
            self._collect_phandles(child, path)
    
    def _extract_power_nodes(self) -> None:
        """Extract regulator nodes from the DTS tree.

        Power domain controllers are not regulators; devices reference them
        through ``power-domains``, kept in ``device_power_domains``.
        """
        self._regulator_nodes: List[tuple] = []  # (reg_name, dts_node)

        def traverse(node: Dict[str, Any], path: str = "") -> None:
            node_type = node.get("type")
            if node_type not in ("node", "root"):
                return
            
            node_name = node.get("name", "")
            props = node.get("properties", {})
            
            # A regulator declares regulator-* properties or a regulator-*
            # binding.  Names prove nothing: `pmic@0`, its `regulators`
            # container and the `pmic-pins` pinctrl group are not rails.
            compatible = props.get("compatible", [])
            is_regulator = any(k.startswith("regulator-") for k in props) or any(
                str(c).startswith("regulator-")
                for c in (compatible if isinstance(compatible, list) else [compatible])
            )
            # regulator-state-* sub-nodes describe operating modes, not devices
            if node_name.lower().startswith("regulator-state"):
                is_regulator = False

            if is_regulator and node_type == "node":  # skip root
                self._extract_regulator(node, f"{path}/{node_name}")
            
            # recurse
            child_path = path if node_name in ("", "/") else f"{path}/{node_name}"
            for child in node.get("children", []):
                traverse(child, child_path)

        traverse(self.dts_tree)
        self._link_regulator_parents()

    def _link_regulator_parents(self) -> None:
        """Resolve ``vin-supply`` phandles into parent links and supply edges.

        Without this pass the power tree has no edges at all, so FMEA blast
        radius, shell cascades and PS-003 all see a flat forest of roots.
        """
        for reg_name, node in self._regulator_nodes:
            vin = node.get("properties", {}).get("vin-supply")
            if vin is None:
                continue
            refs = self._parse_phandle_cell_refs(vin, None, 0)
            if not refs:
                continue
            parent_name = refs[0].split(":", 1)[0]
            if parent_name == reg_name:
                self.power_tree.self_supplied.append(reg_name)
            elif (parent_name in self.power_tree.nodes
                    and reg_name in self.power_tree.nodes):
                self.power_tree.nodes[reg_name].parent = parent_name
                self.power_tree.add_edge(parent_name, reg_name)

    def _extract_regulator(self, node: Dict[str, Any], path: str) -> None:
        """Extract a single regulator from a DTS node."""
        node_name = node.get("name", "regulator")
        props = node.get("properties", {})

        # Prefer the label as the name.  A binary has none, and node names repeat:
        # rk3582-radxa-e52c.dts has a regulator@42 on two buses.  Use the path then.
        actual_name = node.get("label") or node_name
        if actual_name in self.power_tree.nodes:
            actual_name = path
        if actual_name in self.power_tree.nodes:
            # an overlay that overrides the same regulator twice
            self._regulator_names[id(node)] = actual_name
            return

        def volts(prop: str) -> Optional[float]:
            microvolts = _get_int_prop(props, prop, -1)
            return None if microvolts < 0 else microvolts / 1_000_000

        # detect regulator type from node name
        reg_type = "unknown"
        name_lower = node_name.lower()
        if "fixed" in name_lower:
            reg_type = "fixed"
        elif "ldo" in name_lower:
            reg_type = "ldo"
        elif "buck" in name_lower or "dcdc" in name_lower:
            reg_type = "buck"
        elif "pmic" in name_lower:
            reg_type = "pmic"
        
        reg = Regulator(
            name=actual_name,
            path=path,
            type=reg_type,
            voltage_min=volts("regulator-min-microvolt"),
            voltage_max=volts("regulator-max-microvolt"),
            # regulator.yaml and fixed-regulator.yaml; the generic property wins, as
            # in _regulator_get_enable_time() of drivers/regulator/core.c.
            # regulator-ramp-delay is no time but a rate in uV/us, used by Linux when
            # a running regulator changes its voltage.
            startup_delay_us=_get_int_prop(
                props, "regulator-enable-ramp-delay",
                _get_int_prop(props, "startup-delay-us", 0)),
            always_on=bool(props.get("regulator-always-on", False)),
            boot_on=bool(props.get("regulator-boot-on", False)),
        )

        self.power_tree.add_regulator(reg)
        self._regulator_nodes.append((actual_name, node))
        self._regulator_names[id(node)] = actual_name
    
    def _extract_clock_nodes(self) -> None:
        """Extract clock providers and clocks from the DTS tree."""
        def traverse(node: Dict[str, Any]) -> None:
            if node.get("type") not in ("node", "root"):
                return

            node_name = node.get("name", "")
            props = node.get("properties", {})

            # A provider has #clock-cells, or at least a clock-frequency under a
            # clock-like name; pinctrl groups such as `aupll-clk` have neither.
            if "#clock-cells" in props or ("clock-frequency" in props and any(
                    x in node_name.lower() for x in ["clock", "pll", "osc", "xtal"])):
                self._extract_clock_provider(node)

            # recurse
            for child in node.get("children", []):
                traverse(child)

        traverse(self.dts_tree)
    
    def _extract_clock_provider(self, node: Dict[str, Any]) -> None:
        """Extract a clock provider from a DTS node."""
        node_name = node.get("name", "clock")
        label = node.get("label") or node_name
        props = node.get("properties", {})
        
        # infer provider type from node name
        name_lower = node_name.lower()
        if "pll" in name_lower:
            provider_type = "pll"
        elif "cru" in name_lower or "clock-controller" in name_lower:
            provider_type = "cru"
        elif "osc" in name_lower or "xtal" in name_lower:
            provider_type = "fixed"
        else:
            provider_type = "gate"

        provider = ClockProvider(
            name=label,
            type=provider_type,
        )
        
        try:
            self.clock_tree.add_provider(provider)
        except ValueError:
            pass
        
        # extract clock outputs from child nodes
        children = node.get("children", [])
        for child in children:
            child_name = child.get("name", "")
            if "clock" in child_name.lower() or "clk" in child_name.lower():
                self._extract_clock_from_provider(provider, child)
    
    def _extract_clock_from_provider(self, provider: ClockProvider, node: Dict[str, Any]) -> None:
        """Extract a clock from a provider child node."""
        clock_name = node.get("name", "clock")
        
        clock = Clock(
            name=clock_name,
            provider=provider.name,
            rate=0,
        )

        # extract frequency from clock-frequency property
        props = node.get("properties", {})
        if "clock-frequency" in props:
            freq_val = props.get("clock-frequency", 0)
            if isinstance(freq_val, list) and len(freq_val) > 0:
                freq_val = freq_val[0]
            clock.rate = int(freq_val)
        
        try:
            self.clock_tree.add_clock(clock)
        except ValueError:
            pass
    
    def _parse_phandle_cell_refs(
        self,
        cells_raw: Any,
        cells_prop: Optional[str],
        default_cells: int = 1,
    ) -> List[str]:
        """Resolve a flat phandle+specifier cell array into provider-name strings.

        In a pre-compiled DTS (dtc output) symbolic references such as ``&cru``
        are replaced by their numeric phandle (e.g. ``0x0a``), so a property
        like ``clocks = <&cru ARMCLK_CLUSTER0>`` becomes ``<0x0a 0x00>``.  The
        parser therefore yields a flat integer list ``[10, 0]``.  This method:

        1. Looks up the first integer as a numeric phandle.
        2. Reads ``cells_prop`` (e.g. ``#clock-cells``) from the resolved node
           to determine how many specifier cells follow.
        3. Returns ``"provider_name:spec"`` strings that CK-102 / PD-001 can
           validate against registered providers.

        Unresolvable numeric phandles are skipped.  An unresolvable label is
        returned under its own name so rules can report it, except in a
        ``/plugin/`` overlay, where labels may belong to the base tree.
        """
        if not isinstance(cells_raw, list):
            cells_raw = [cells_raw]
        # multi-entry properties (`clocks = <&cru 15>, <&pll 3>`) parse as a
        # list of lists — flatten so every entry is visited
        if any(isinstance(c, list) for c in cells_raw):
            flat: List[Any] = []
            for c in cells_raw:
                if isinstance(c, list):
                    flat.extend(c)
                else:
                    flat.append(c)
            cells_raw = flat

        refs: List[str] = []
        i = 0
        while i < len(cells_raw):
            cell = cells_raw[i]
            if isinstance(cell, int):
                provider_node = self.numeric_phandle_map.get(cell)
                if provider_node is not None:
                    # determine number of specifier cells from the provider
                    if cells_prop is not None:
                        n_cells_val = provider_node.get("properties", {}).get(
                            cells_prop, default_cells
                        )
                        if isinstance(n_cells_val, list):
                            n_cells_val = n_cells_val[0] if n_cells_val else default_cells
                        try:
                            n_cells = int(n_cells_val)
                        except (TypeError, ValueError):
                            n_cells = default_cells
                    else:
                        n_cells = default_cells  # 0 for *-supply refs

                    specifiers = cells_raw[i + 1: i + 1 + n_cells]
                    provider_name = (
                        self._regulator_names.get(id(provider_node))
                        or provider_node.get("label")
                        or provider_node.get("name")
                        or f"phandle{cell}"
                    )
                    spec_str = "_".join(str(s) for s in specifiers)
                    refs.append(
                        f"{provider_name}:{spec_str}" if spec_str else provider_name
                    )
                    i += 1 + n_cells
                else:
                    # Unresolvable numeric phandle — skip it and its assumed cells
                    i += 1 + default_cells
            elif isinstance(cell, str) and cell.startswith("&"):
                # Symbolic phandle reference (non-compiled DTS).  Consume the
                # specifier cells that follow, otherwise a flat multi-entry
                # list like <&cru 15 &cru 16> would misparse the specifier as
                # the next phandle position.
                provider_node = self.phandle_map.get(cell)
                if cells_prop is not None and provider_node is not None:
                    n_cells_val = provider_node.get("properties", {}).get(
                        cells_prop, default_cells
                    )
                    if isinstance(n_cells_val, list):
                        n_cells_val = n_cells_val[0] if n_cells_val else default_cells
                    try:
                        n_cells = int(n_cells_val)
                    except (TypeError, ValueError):
                        n_cells = default_cells
                else:
                    n_cells = default_cells if cells_prop is not None else 0

                if provider_node is not None:
                    provider_name = (
                        self._regulator_names.get(id(provider_node))
                        or provider_node.get("label")
                        or provider_node.get("name")
                        or cell[1:]
                    )
                    specifiers = cells_raw[i + 1: i + 1 + n_cells]
                    spec_str = "_".join(str(s) for s in specifiers)
                    refs.append(
                        f"{provider_name}:{spec_str}" if spec_str else provider_name
                    )
                elif not self._may_be_elsewhere(cell):
                    refs.append(cell[1:])
                i += 1 + n_cells
            else:
                i += 1
        return refs

    def _link_device_clocks(self) -> None:
        """Populate ``ClockProvider.outputs`` from ``device_clocks`` links.

        Without this pass every provider whose outputs list is empty is treated
        as orphaned by CK-104, even when devices in ``device_clocks`` actively
        reference it (e.g. the SCMI protocol@14 clock controller).
        """
        for _device_name, clock_list in self.device_clocks.items():
            for clock_ref in clock_list:
                provider_name = clock_ref.split(":", 1)[0] if ":" in clock_ref else clock_ref
                provider = self.clock_tree.providers.get(provider_name)
                if provider is not None and clock_ref not in provider.outputs:
                    provider.outputs.append(clock_ref)

    def _link_device_supplies(self) -> None:
        """Populate ``Regulator.consumers`` based on ``device_supplies`` links.

        Without this pass ``power_tree.is_orphaned()`` always returns True for
        every regulator because ``consumers`` is never set, causing PD-006 to
        fire on every regulator defined in the tree.
        """
        for device_name, supplies in self.device_supplies.items():
            for supply in supplies:
                reg_name = supply.split(":", 1)[0] if ":" in supply else supply
                reg = self.power_tree.nodes.get(reg_name)
                if reg is not None and device_name not in reg.consumers:
                    reg.consumers.append(device_name)

    def _extract_devices(self) -> None:
        """Extract ordinary device nodes from the DTS tree."""

        # Sub-tree roots whose children are configuration groups rather than
        # independent peripheral devices.  Nodes under these containers should
        # not be treated as individual devices by the rule engine.
        _SKIP_SUBTREES = frozenset({
            "pinctrl", "thermal-zones", "reserved-memory", "cpu-map",
            "opp-table-cluster0", "opp-table-cluster1", "opp-table-cluster2",
            "opp-table-gpu", "opp-table-npu",
        })

        def traverse(node: Dict[str, Any], parent_path: str = "",
                     depth: int = 0, skip: bool = False,
                     parent_ir: Optional[IRNode] = None) -> None:
            if node.get("type") not in ("node", "root"):
                return

            node_name = node.get("name", "")
            props = node.get("properties", {})
            if node.get("type") == "root" or node_name in ("", "/"):
                node_path = ""
            else:
                node_path = f"{parent_path}/{node_name}"

            if skip:
                # Inside a structural container: recurse but don't add as device.
                for child in node.get("children", []):
                    traverse(child, node_path, depth + 1, skip=True,
                             parent_ir=parent_ir)
                return

            # skip root, "/" node, and clock/regulator/power nodes
            child_parent_ir = parent_ir
            if node.get("type") == "node" and node_name != "/" and not any(
                x in node_name.lower() for x in ["clock", "regulator", "power"]
            ):
                # model as a generic IRNode device; on a name collision the
                # full path becomes the key so same-named nodes under
                # different parents don't overwrite each other
                key = node_name if node_name not in self.devices else node_path
                ir_node = IRNode(
                    name=node_name,
                    path=node_path or f"/{node_name}",
                    properties=dict(props),
                    source_line=node.get("line"),
                    parent=parent_ir,
                )
                if parent_ir is not None:
                    parent_ir.children.append(ir_node)
                self.devices[key] = ir_node
                child_parent_ir = ir_node

                # extract power-domain references (phandle+specifier pair)
                if "power-domains" in props:
                    pd_refs = self._parse_phandle_cell_refs(
                        props["power-domains"], "#power-domain-cells", 1
                    )
                    if pd_refs:
                        self.device_power_domains[key] = pd_refs

                # extract *-supply regulator references (single phandle, no specifier)
                for prop_name, prop_val in props.items():
                    if prop_name.endswith("-supply"):
                        supply_refs = self._parse_phandle_cell_refs(
                            prop_val, None, 0
                        )
                        if supply_refs:
                            existing = self.device_supplies.get(key, [])
                            existing.extend(supply_refs)
                            self.device_supplies[key] = existing

                # extract clock references (phandle+specifier pairs)
                if "clocks" in props:
                    clock_refs = self._parse_phandle_cell_refs(
                        props["clocks"], "#clock-cells", 1
                    )
                    if clock_refs:
                        self.device_clocks[key] = clock_refs

            # Determine whether children are inside a structural container
            skip_children = node_name.split("@")[0] in _SKIP_SUBTREES
            for child in node.get("children", []):
                traverse(child, node_path, depth + 1, skip=skip_children,
                         parent_ir=child_parent_ir)

        traverse(self.dts_tree)


def dts_to_soc(dts_tree: Dict[str, Any], soc_name: str = "unknown") -> SoC:
    """Map a DTS nested-dict tree to a SoC model."""
    mapper = DTSMapper(dts_tree, soc_name)
    return mapper.map()
