/** Energy: this-month cost report (unit + standing + projection vs
 * budget), a daily-use chart built from meter readings, tariff history
 * and add-reading / add-tariff flows. */
import { useEffect, useMemo, useState } from "react";
import { toast } from "sonner";
import {
  Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";
import { Gauge, Plus, Zap } from "lucide-react";
import { api } from "../api/client";
import { useApi } from "../api/useApi";
import { useReady } from "../api/hooks";
import type { components } from "../api/schema";
import { Panel } from "../components/Panel";
import { Badge } from "../components/Badge";
import { Money } from "../components/Money";
import { Button } from "../components/Button";
import { Dialog } from "../components/Dialog";
import { Field, Input, Select } from "../components/Field";
import { PageHeader, Stat } from "../components/Display";
import { EmptyState, ErrorState, Skeleton } from "../components/Feedback";
import {
  formatDayMonth, formatKwh, formatPence, formatSmartDate, formatUnitRate,
  toISODate,
} from "../lib/format";

type Tariff = components["schemas"]["EnergyTariffOut"];
type EnergyConfig = components["schemas"]["EnergyConfigOut"];
type MeterMode = components["schemas"]["EnergyMeterPatch"]["mode"];

const discoveryMessages = {
  ready: "Waiting for the Home Assistant integration to discover your meter.",
  no_source: "Choose a grid consumption meter in the Home Assistant Energy dashboard.",
  multiple_sources: "Home Assistant has multiple grid consumption sources. Select your preferred meter.",
  recorder_unavailable: "Enable Recorder in Home Assistant to import electricity readings.",
  unsupported_source: "Check the meter ID and its long-term electricity statistics in Home Assistant.",
};

export function Energy() {
  const ready = useReady();
  const [rev, setRev] = useState(0);
  const [addingReading, setAddingReading] = useState(false);
  const [addingTariff, setAddingTariff] = useState(false);
  const [managingMeter, setManagingMeter] = useState(false);
  const config = useApi(() => api.get("/api/v1/energy/config"), ready, [rev]);
  const tariffs = useApi(() => api.get("/api/v1/energy/tariffs"), ready, [rev]);
  const readings = useApi(() => api.get("/api/v1/energy/readings"), ready, [rev]);
  const today = new Date();
  const firstDay = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 29);
  const startDay = toISODate(firstDay);
  const endDay = toISODate(today);
  const firstTariff = tariffs.data?.[0]?.effective_from;
  const pricedFrom = firstTariff && firstTariff > startDay ? firstTariff : startDay;
  const monthStart = toISODate(new Date(today.getFullYear(), today.getMonth(), 1));
  const canPriceMonth = firstTariff != null && firstTariff <= monthStart;
  const report = useApi(
    () => api.get("/api/v1/energy/report"),
    ready && canPriceMonth, [rev, canPriceMonth]);
  const estimate = useApi(
    () => api.get("/api/v1/energy/estimate", { query: { start: pricedFrom, end: endDay } }),
    ready && firstTariff != null && pricedFrom <= endDay, [rev, firstTariff, pricedFrom, endDay]);
  const refreshMeter = config.refetch;
  const refreshReadings = readings.refetch;
  const refreshReport = report.refetch;
  const refreshEstimate = estimate.refetch;
  useEffect(() => {
    if (!ready || (!config.data?.auto_link && !config.data?.meter_entity)) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState !== "visible") return;
      refreshMeter();
      refreshReadings();
      refreshReport();
      refreshEstimate();
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [ready, config.data?.auto_link, config.data?.meter_entity, refreshMeter,
    refreshReadings, refreshReport, refreshEstimate]);
  const refresh = () => setRev((r) => r + 1);

  const days = useMemo(() => {
    const measured = (readings.data ?? []).filter((day) => day.date >= startDay && day.date <= endDay);
    if (measured.length === 0) return [];
    const wattHours = new Map(measured.map((day) => [day.date, day.wh]));
    const estimates = new Map((estimate.data?.days ?? []).map((day) =>
      [day.date, day.unit_pence + day.standing_pence]));
    const first = new Date(`${startDay}T12:00:00`);
    return Array.from({ length: 30 }, (_, offset) => {
      const date = toISODate(new Date(first.getFullYear(), first.getMonth(), first.getDate() + offset));
      const wh = wattHours.get(date);
      return { date, wh, kwh: wh == null ? null : wh / 1000, cost: estimates.get(date) };
    });
  }, [estimate.data, readings.data, startDay, endDay]);
  const latestImport = readings.data?.filter((day) => day.source === "ha_statistics").at(-1);
  const activeMeter = config.data?.meter_entity;
  const hasActiveMeterReading = readings.data?.some((day) => day.meter_entity === activeMeter);
  const linkedMeterIssue = config.data?.discovery_status === "unsupported_source"
    || config.data?.discovery_status === "recorder_unavailable"
    ? discoveryMessages[config.data.discovery_status] : null;
  const meterHint = linkedMeterIssue ?? (readings.data && !hasActiveMeterReading
    ? "Waiting for a complete day from this meter. Check Home Assistant’s Developer Tools → Statistics if no readings arrive."
    : null);
  const r = report.data;

  return (
    <div>
      <PageHeader
        title="Energy"
        description="Meter readings, tariffs and what the month is shaping up to cost."
        actions={
          <>
            <Button variant="secondary" onClick={() => setAddingTariff(true)}><Plus /> Add tariff</Button>
            <Button variant="primary" onClick={() => setAddingReading(true)}><Plus /> Add reading</Button>
          </>
        }
      />

      {[config, readings, tariffs, report, estimate].map((state, index) =>
        state.error && <ErrorState key={index} message={state.error} onRetry={state.refetch} />)}
      {config.data && (
        <Panel className="mb-4" title="Home Assistant meter"
          description="Imports the last seven completed days of electricity use."
          actions={<Button variant="secondary" onClick={() => setManagingMeter(true)}>Manage meter</Button>}>
          <p className="wrap-anywhere text-sm text-fg">
            {config.data.meter_entity
              ? `${config.data.auto_link ? "Linked automatically" : "Linked manually"} · ${config.data.meter_entity}`
              : config.data.auto_link === false
                ? "Automatic import is off."
                : discoveryMessages[config.data.discovery_status ?? "ready"]}
          </p>
          {latestImport && (
            <p className="mt-1 text-[13px] text-fg-subtle">Latest imported day · {formatSmartDate(latestImport.date)}</p>
          )}
          {activeMeter && meterHint && (
            <p className="mt-1 text-[13px] text-fg-subtle">{meterHint}</p>
          )}
        </Panel>
      )}

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        {canPriceMonth && report.loading ? (
          [0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-24 rounded-xl" />)
        ) : r ? (
          <>
            <Stat className="rounded-xl border border-border bg-surface p-4 shadow-card" label="This month so far"
              value={<Money pence={r.total_pence} />}
              hint={`${formatDayMonth(r.month_start)} – ${formatDayMonth(r.through)}`} />
            <Stat className="rounded-xl border border-border bg-surface p-4 shadow-card" label="Projected month"
              value={r.projected_total_pence !== null ? <Money pence={r.projected_total_pence} /> : "—"}
              hint={r.budget_pence !== null ? `budget ${formatPence(r.budget_pence)}` : "no budget set"} />
            <Stat className="rounded-xl border border-border bg-surface p-4 shadow-card" label="Daily average"
              value={r.avg_daily_wh !== null ? formatKwh(r.avg_daily_wh) : "—"}
              hint={r.missing_days ? `${r.missing_days} days unpriced` : "all days priced"} />
            <Stat className="rounded-xl border border-border bg-surface p-4 shadow-card" label="Budget position"
              value={r.projected_variance_pence !== null ? <Money pence={r.projected_variance_pence} signed tone="variance" /> : "—"}
              hint={r.projected_variance_pence !== null ? "projected vs budget" : "set a budget to compare"} />
          </>
        ) : null}
      </div>

      <div className="grid gap-4 lg:grid-cols-[1fr_320px]">
        <Panel title="Daily use — last 30 days" description="kWh per day from meter readings">
          {readings.data == null ? (readings.loading ? <Skeleton className="h-64 w-full" /> : null) : days.length === 0 ? (
            <EmptyState compact icon={Gauge} title="No readings in the last 30 days"
              description="Link a meter or add a reading to track daily consumption." />
          ) : (
            <div role="img" aria-label="Daily electricity use over the last 30 days" className="h-64 w-full">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={days} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
                  <CartesianGrid vertical={false} stroke="var(--chart-grid)" strokeDasharray="3 4" />
                  <XAxis dataKey="date" tickFormatter={formatDayMonth} tickLine={false} axisLine={false} minTickGap={40} tick={{ fill: "var(--fg-subtle)", fontSize: 11.5 }} dy={6} />
                  <YAxis tickLine={false} axisLine={false} width={40} tick={{ fill: "var(--fg-subtle)", fontSize: 11.5 }} />
                  <Tooltip
                    cursor={{ fill: "var(--surface-3)" }}
                    content={({ active, payload }) => {
                      const d = payload?.[0]?.payload;
                      if (!active || !d) return null;
                      return (
                        <div className="rounded-lg border border-border bg-surface px-3 py-2 text-[12.5px] shadow-lg">
                          <p className="text-fg-subtle">{formatSmartDate(d.date)}</p>
                          <p className="tnum font-semibold">{formatKwh(d.wh)}{d.cost != null && ` · ${formatPence(d.cost)}`}</p>
                        </div>
                      );
                    }}
                  />
                  <Bar dataKey="kwh" fill="var(--chart-line)" radius={[3, 3, 0, 0]} isAnimationActive={false} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          )}
        </Panel>

        <Panel flush title="Tariffs" description="Unit rate history"
          actions={<Badge tone="neutral">{tariffs.data?.length ?? "—"}</Badge>}>
          {tariffs.data == null ? (tariffs.loading ? <Skeleton className="h-12" /> : null) : tariffs.data.length === 0 ? (
            <EmptyState compact icon={Zap} title="No tariffs"
              description="Add your unit rate and standing charge." />
          ) : (
            <ul className="divide-y divide-border">
              {(tariffs.data ?? []).map((t: Tariff) => (
                <li key={t.id} className="px-4 py-3">
                  <p className="text-[13.5px] font-medium">
                    {formatUnitRate(t.unit_rate_millipence)}p/kWh
                  </p>
                  <p className="text-[12px] text-fg-subtle">
                    + {formatPence(t.standing_charge_pence)}/day standing · from {formatSmartDate(t.effective_from)}
                  </p>
                </li>
              ))}
            </ul>
          )}
        </Panel>
      </div>

      {managingMeter && config.data && (
        <MeterDialog config={config.data} onClose={() => setManagingMeter(false)} onSaved={refresh} />
      )}
      <AddReadingDialog open={addingReading} onOpenChange={setAddingReading} onSaved={refresh} />
      <AddTariffDialog open={addingTariff} onOpenChange={setAddingTariff} onSaved={refresh} />
    </div>
  );
}

function MeterDialog({ config, onClose, onSaved }: {
  config: EnergyConfig;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [mode, setMode] = useState<MeterMode>(config.auto_link !== false ? "automatic" : config.meter_entity ? "manual" : "off");
  const [meter, setMeter] = useState(config.meter_entity ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await api.patch("/api/v1/energy/config", {
        body: mode === "manual" ? { mode, meter_entity: meter.trim() } : { mode },
      });
      onSaved();
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't save the meter.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}
      title="Manage electricity meter"
      description="Use the Home Assistant Energy dashboard source, choose a meter, or turn off imports."
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>Cancel</Button>
          <Button variant="primary" onClick={save} disabled={saving || (mode === "manual" && !meter.trim())}>Save meter</Button>
        </>
      }>
      <div className="space-y-4">
        <Field label="Meter connection">
          {(id) => <Select id={id} value={mode} onChange={(event) => setMode(event.target.value as MeterMode)}>
            <option value="automatic">Use the Home Assistant Energy dashboard</option>
            <option value="manual">Select a meter manually</option>
            <option value="off">Off</option>
          </Select>}
        </Field>
        {mode === "manual" && (
          <Field label="Home Assistant statistic ID" hint="Find the meter ID under Developer Tools → Statistics in Home Assistant.">
            {(id) => <Input id={id} value={meter} onChange={(event) => setMeter(event.target.value)}
              placeholder="sensor.grid_consumption" maxLength={200} />}
          </Field>
        )}
        {error && <p className="text-sm text-negative" role="alert">{error}</p>}
      </div>
    </Dialog>
  );
}

function AddReadingDialog({ open, onOpenChange, onSaved }: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  onSaved: () => void;
}) {
  const [date, setDate] = useState(toISODate(new Date()));
  const [reading, setReading] = useState("");
  const [busy, setBusy] = useState(false);
  const valid = /^\d+(\.\d+)?$/.test(reading);
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!valid) return;
    setBusy(true);
    api.post("/api/v1/energy/readings", {
      body: { date, wh: Math.round(Number(reading) * 1000), source: "manual" },
    })
      .then(() => { toast.success("Reading saved"); setReading(""); onSaved(); onOpenChange(false); })
      .catch((err: Error) => toast.error(err.message))
      .finally(() => setBusy(false));
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Add daily electricity use"
      description="Enter the electricity used on the selected day in kWh. For a cumulative meter, subtract the previous day's reading first."
      footer={<>
        <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
        <Button variant="primary" type="submit" form="ff-reading" disabled={!valid || busy}>{busy ? "Saving…" : "Save reading"}</Button>
      </>}>
      <form id="ff-reading" onSubmit={submit} className="grid gap-4">
        <Field label="Electricity used that day (kWh)">{(id) => <Input id={id} autoFocus inputMode="decimal" placeholder="e.g. 8.25" value={reading} onChange={(e) => setReading(e.target.value.trim())} />}</Field>
        <Field label="Date">{(id) => <Input id={id} type="date" value={date} onChange={(e) => setDate(e.target.value)} />}</Field>
      </form>
    </Dialog>
  );
}

function AddTariffDialog({ open, onOpenChange, onSaved }: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  onSaved: () => void;
}) {
  const [from, setFrom] = useState(toISODate(new Date()));
  const [rate, setRate] = useState("");
  const [standing, setStanding] = useState("");
  const [busy, setBusy] = useState(false);
  const valid = /^\d+(\.\d+)?$/.test(rate) && /^\d+(\.\d{1,2})?$/.test(standing);
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!valid) return;
    setBusy(true);
    api.post("/api/v1/energy/tariffs", {
      body: {
        effective_from: from,
        unit_rate_millipence: Math.round(Number(rate) * 1000),
        standing_charge: standing,
      },
    })
      .then(() => { toast.success("Tariff saved"); setRate(""); setStanding(""); onSaved(); onOpenChange(false); })
      .catch((err: Error) => toast.error(err.message))
      .finally(() => setBusy(false));
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Add tariff"
      description="From your bill — unit rate in pence per kWh, standing charge in £ per day."
      footer={<>
        <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
        <Button variant="primary" type="submit" form="ff-tariff" disabled={!valid || busy}>{busy ? "Saving…" : "Save tariff"}</Button>
      </>}>
      <form id="ff-tariff" onSubmit={submit} className="grid gap-4">
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Unit rate (pence/kWh)" hint="e.g. 24.5">{(id) => <Input id={id} inputMode="decimal" value={rate} onChange={(e) => setRate(e.target.value.trim())} />}</Field>
          <Field label="Standing charge (£/day)" hint="e.g. 0.53">{(id) => <Input id={id} inputMode="decimal" value={standing} onChange={(e) => setStanding(e.target.value.trim())} />}</Field>
        </div>
        <Field label="Effective from">{(id) => <Input id={id} type="date" value={from} onChange={(e) => setFrom(e.target.value)} />}</Field>
      </form>
    </Dialog>
  );
}
