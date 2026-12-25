import { kongApi } from './client';

export type NetworkIrrigationSystemType =
  | 'none'
  | 'center_pivot'
  | 'linear_move'
  | 'reel'
  | 'sprinkler'
  | 'drip'
  | 'valve_network';

export interface PumpingTest {
  source_ref: string;
  duration_min: number;
  static_level_m: number;
  pumping_level_m: number;
  discharge_m3_h: number;
}

export type PumpingReports = Record<string, PumpingTest & {
  drawdown_m: number;
  specific_capacity_m3_h_per_m: number;
  sustainable_yield_m3_h: null;
}>;

export interface HourlyNetworkPlan {
  pumping_tests?: PumpingReports;
  unmet_m3: number; required_tdh_m: number; constraints: string[]; epanet_duty_inp: string;
  hours: Array<{at: string; pv_kw: number; delivered_m3: number; end_storage_m3: number; spill_m3: number; energy_used_kwh: number}>;
}
export interface IrrigationNetworkInput {
  hourlyScenario?: {
    source_ref: string; start_at: string;
    curve: Array<{flow_m3_h:number;head_m:number;efficiency:number}>;
    pv: {capacity_kwp:number;derate:number;temperature_coefficient_per_c:number};
    hours: Array<{demand_m3:number;well_inflows_m3_h:Record<string,number>;irradiance_w_m2:number;ambient_temp_c:number}>;
  };
  tenantId: string;
  authScope?: string;
  fieldId: string;
  seasonId?: string | null;
  requiredGrossVolumeM3: number;
  wellFlowsM3h: number[];
  pumpingTests?: Array<PumpingTest | undefined>;
  reservoirCapacityM3: number;
  reservoirCurrentM3: number;
  reservoirMinimumM3: number;
  reservoirEvaporationM3h?: number;
  reservoirSeepageM3h?: number;
  boosterFlowM3h: number;
  boosterHeadM?: number;
  boosterMotorKw?: number;
  boosterPumpEfficiency: number;
  boosterMotorEfficiency: number;
  pipeLengthM: number;
  pipeDiameterMm: number;
  hazenWilliamsC: number;
  elevationChangeM: number;
  minorLossM: number;
  safetyMarginM: number;
  systemType: NetworkIrrigationSystemType;
  systemName?: string;
  systemFlowM3h?: number;
  systemPressureBar?: number;
  radiusM?: number;
  operatingArcDeg?: number;
  machineLengthM?: number;
  travelLengthM?: number;
  hoseLengthM?: number;
  hoseDiameterMm?: number;
  zoneCount?: number;
  concurrentZones?: number;
  emitterCount?: number;
  emitterFlowLph?: number;
  sprinklerCount?: number;
  sprinklerFlowM3h?: number;
  wettedAreaHa?: number;
}

export interface IrrigationNetworkResult {
  status: 'pass' | 'degraded' | 'fail' | 'incomplete';
  machine_mode: 'selected' | 'none';
  selected_machines: Array<Record<string, unknown>>;
  pivot_mode: 'selected' | 'none';
  selected_pivots: Array<Record<string, unknown>>;
  reservoir_balance: Record<string, unknown> & {hourly_scenario?: HourlyNetworkPlan; pumping_tests?: PumpingReports};
  booster: Record<string, number | null>;
  segments: Array<Record<string, unknown>>;
  scenarios: Array<Record<string, unknown>>;
  warnings: string[];
  blocking_constraints: string[];
  content_digest: string;
}

export async function calculateReservoirBoosterNetwork(input: IrrigationNetworkInput): Promise<IrrigationNetworkResult> {
  if (input.pumpingTests && input.pumpingTests.length !== input.wellFlowsM3h.length) {
    throw new Error('يجب مطابقة كل اختبار ضخ مع البئر الذي قيس فيه.');
  }
  const machineId = `machine:${input.fieldId}:1`;
  const hasMachine = input.systemType !== 'none';
  const irrigationMachines = hasMachine ? [{
    machine_id: machineId,
    name: input.systemName || 'نظام ري الحقل',
    field_id: input.fieldId,
    system_type: input.systemType,
    enabled: true,
    design_flow_m3_h: input.systemFlowM3h,
    required_inlet_pressure_bar: input.systemPressureBar,
    radius_m: input.systemType === 'center_pivot' ? input.radiusM : undefined,
    operating_arc_deg: input.systemType === 'center_pivot' ? (input.operatingArcDeg ?? 360) : undefined,
    machine_length_m: input.systemType === 'linear_move' ? input.machineLengthM : undefined,
    travel_length_m: input.systemType === 'linear_move' ? input.travelLengthM : undefined,
    hose_length_m: input.systemType === 'reel' ? input.hoseLengthM : undefined,
    hose_internal_diameter_mm: input.systemType === 'reel' ? input.hoseDiameterMm : undefined,
    zone_count: ['drip', 'valve_network'].includes(input.systemType) ? input.zoneCount : undefined,
    concurrent_zones: ['drip', 'valve_network'].includes(input.systemType) ? input.concurrentZones : undefined,
    emitter_count: input.systemType === 'drip' ? input.emitterCount : undefined,
    emitter_flow_lph: input.systemType === 'drip' ? input.emitterFlowLph : undefined,
    sprinkler_count: input.systemType === 'sprinkler' ? input.sprinklerCount : undefined,
    sprinkler_flow_m3_h: input.systemType === 'sprinkler' ? input.sprinklerFlowM3h : undefined,
    wetted_area_ha: input.wettedAreaHa,
  }] : [];

  const { data } = await kongApi.post('/api/v1/irrigation/engineering/network-calculate', {
    ...(input.hourlyScenario && { hourly_scenario: input.hourlyScenario }),
    tenant_id: input.tenantId,
    field_id: input.fieldId,
    season_id: input.seasonId ?? null,
    required_gross_volume_m3: input.requiredGrossVolumeM3,
    // Field-scoped calculation slots, not verified asset-registry identifiers.
    wells: input.wellFlowsM3h.map((flow, i) => ({ well_id: `well:${input.fieldId}:${i + 1}`, available_flow_m3_h: flow, enabled: flow > 0,
      ...(input.pumpingTests?.[i] && { pumping_test: input.pumpingTests[i] }),
    })),
    reservoir: {
      reservoir_id: `reservoir:${input.fieldId}`,
      capacity_m3: input.reservoirCapacityM3,
      current_volume_m3: input.reservoirCurrentM3,
      minimum_operating_volume_m3: input.reservoirMinimumM3,
      evaporation_loss_m3_h: input.reservoirEvaporationM3h ?? 0,
      seepage_loss_m3_h: input.reservoirSeepageM3h ?? 0,
    },
    booster: {
      pump_id: `booster:${input.fieldId}`,
      design_flow_m3_h: input.boosterFlowM3h,
      design_head_m: input.boosterHeadM ?? null,
      installed_motor_power_kw: input.boosterMotorKw ?? null,
      pump_efficiency: input.boosterPumpEfficiency,
      motor_efficiency: input.boosterMotorEfficiency,
      suction_loss_m: 1,
    },
    segments: [{
      segment_id: 'mainline-1',
      from_node: `reservoir:${input.fieldId}`,
      to_node: hasMachine ? machineId : `field:${input.fieldId}`,
      length_m: input.pipeLengthM,
      internal_diameter_mm: input.pipeDiameterMm,
      hazen_williams_c: input.hazenWilliamsC,
      elevation_change_m: input.elevationChangeM,
      minor_loss_m: input.minorLossM,
    }],
    irrigation_machines: irrigationMachines,
    requested_machine_ids: hasMachine ? [machineId] : [],
    pivots: [],
    requested_pivot_ids: [],
    safety_margin_m: input.safetyMarginM,
  }, input.authScope ? { expectedAuthScope: input.authScope } : undefined);
  return data as IrrigationNetworkResult;
}
