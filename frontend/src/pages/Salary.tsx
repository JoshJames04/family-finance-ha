/** Salary: employments with current pay figures, payroll run history
 * with per-component forecast-vs-actual breakdown, payslip reconcile
 * for optional evidence checks, and automatic payroll generation. */
import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { undoToast } from "../lib/toast";
import { Briefcase, ChevronDown, Pencil, Plus, Trash2 } from "lucide-react";
import { api, getProfileId } from "../api/client";
import { useApi } from "../api/useApi";
import { useAccounts, useReady } from "../api/hooks";
import type { components } from "../api/schema";
import { PayrollFactsFields, confirmationFacts, poundsToPence } from "../components/PayrollConfirmation";
import { DataView } from "../components/DataView";
import { BonusDialog, SalaryBonuses, SharePaymentPicker, type SharePaymentMethod } from "../components/SalaryBonuses";
import { Panel } from "../components/Panel";
import { Badge, type BadgeTone } from "../components/Badge";
import { Money } from "../components/Money";
import { Button } from "../components/Button";
import { Dialog } from "../components/Dialog";
import { Field, Input, Select } from "../components/Field";
import { IconTile, PageHeader, Stat } from "../components/Display";
import { ErrorState, Skeleton } from "../components/Feedback";
import { cn } from "../lib/cn";
import { groupOvertimeComponents } from "../lib/payrollComponents";
import {
  formatDayMonth, formatPence, formatSmartDate, toISODate,
} from "../lib/format";

type Employment = components["schemas"]["EmploymentOut"];
type SalaryRevision = components["schemas"]["SalaryRevisionOut"];
type Run = components["schemas"]["PayrollRunOut"];
type Component = components["schemas"]["PayrollComponentOut"];
type Delivery = components["schemas"]["DeliveryOut"];
type RunStatus = components["schemas"]["PayrollRunStatus"];
type Profile = components["schemas"]["ProfileOut"];

type PaydayKind = "fixed_day" | "nth_weekday" | "weekly" | "nightly" | "legacy";
type PaydayValue = {
  kind: PaydayKind;
  day: number | null;
  weekday: number | null;
  nth: number | null;
  adjust: "previous" | "next" | "none";
  raw?: string;
  cutoff_day?: number;
};

const WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const PAYDAY_KINDS: Array<{ value: PaydayKind; label: string }> = [
  { value: "fixed_day", label: "Fixed day of the month" },
  { value: "nth_weekday", label: "Last named weekday of the month" },
  { value: "weekly", label: "Weekly named weekday" },
  { value: "nightly", label: "Nightly" },
];

function parsePayday(raw: string | null | undefined): PaydayValue | null {
  if (!raw) return null;
  if (raw === "last_friday") {
    return { kind: "nth_weekday", day: null, weekday: 4, nth: -1, adjust: "previous", raw };
  }
  try {
    const config = JSON.parse(raw) as Partial<PaydayValue> & { pay_rule?: Partial<PaydayValue> };
    const parsed = config.pay_rule ?? config;
    if (typeof parsed.kind !== "string"
      || !PAYDAY_KINDS.some((item) => item.value === parsed.kind)) {
      return { kind: "legacy", day: null, weekday: null, nth: null, adjust: "previous", raw };
    }
    return {
      kind: parsed.kind as PaydayKind,
      cutoff_day: config.cutoff_day,
      day: parsed.day ?? null,
      weekday: parsed.weekday ?? null,
      nth: parsed.nth ?? null,
      adjust: parsed.adjust ?? "previous",
      raw,
    };
  } catch {
    return { kind: "legacy", day: null, weekday: null, nth: null, adjust: "previous", raw };
  }
}

function serializePayday(value: PaydayValue | null): string | null {
  if (!value) return null;
  if (value.kind === "legacy" && value.raw) return value.raw;
  return JSON.stringify({
    ...(value.cutoff_day == null ? {} : { cutoff_day: value.cutoff_day }),
    adjust: value.adjust,
    day: value.day,
    kind: value.kind,
    nth: value.nth,
    weekday: value.weekday,
  });
}

function paydayLabel(raw: string | null | undefined): string | null {
  const value = parsePayday(raw);
  if (!value) return null;
  if (value.kind === "fixed_day" && value.day) {
    return `${value.day}${value.day === 1 ? "st" : value.day === 2 ? "nd" : value.day === 3 ? "rd" : "th"} of each month (previous Friday at weekends)`;
  }
  if (value.kind === "nth_weekday" && value.weekday !== null) {
    return `Last ${WEEKDAYS[value.weekday]} of each month`;
  }
  if (value.kind === "weekly" && value.weekday !== null) {
    return `Every ${WEEKDAYS[value.weekday]}`;
  }
  if (value.kind === "nightly") return "Nightly";
  if (raw === "last_working_day") return "Last working day of each month";
  if (raw === "last_day") return "Last day of each month";
  try {
    const kind = (JSON.parse(raw ?? "") as { kind?: string }).kind;
    if (kind === "last_working_day") return "Last working day of each month";
    if (kind === "last_day") return "Last day of each month";
  } catch {
    // Preserve unknown legacy values without surfacing JSON in the card.
  }
  return raw && raw.startsWith("{") ? "Existing payday rule" : raw ?? null;
}

function PaydayPicker({ value, onChange }: {
  value: string;
  onChange: (value: string) => void;
}) {
  const parsed = parsePayday(value);
  const kind = parsed?.kind ?? "";
  const update = (patch: Partial<PaydayValue>) => {
    const next: PaydayValue = {
      kind: kind as PaydayKind,
      cutoff_day: parsed?.cutoff_day,
      day: parsed?.day ?? 25,
      weekday: parsed?.weekday ?? 4,
      nth: parsed?.nth ?? -1,
      adjust: parsed?.adjust ?? "previous",
      ...patch,
    };
    onChange(serializePayday(next) ?? "");
  };
  return (
    <div className="grid gap-3">
      <Field label="Payday" hint="Numeric dates move to the previous Friday when they fall on a weekend.">
        {(id) => (
          <Select id={id} value={kind}
            onChange={(e) => {
              if (!e.target.value) {
                onChange("");
                return;
              }
              update({
                kind: e.target.value as PaydayKind,
                day: e.target.value === "fixed_day" ? (parsed?.day ?? 25) : null,
                weekday: e.target.value === "nightly" ? null : (parsed?.weekday ?? 4),
                nth: e.target.value === "nth_weekday" ? -1 : null,
                adjust: e.target.value === "fixed_day" ? "previous" : "none",
              });
            }}>
            <option value="">No payday rule</option>
            {PAYDAY_KINDS.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
            {parsed?.kind === "legacy" && <option value="legacy">Existing legacy rule</option>}
          </Select>
        )}
      </Field>
      {kind === "fixed_day" && (
        <Field label="Day of month">{(id) => (
          <Input id={id} type="number" min={1} max={31}
            value={parsed?.day ?? 25}
            onChange={(e) => update({ day: Math.max(1, Math.min(31, Number(e.target.value) || 1)) })} />
        )}</Field>
      )}
      {kind && kind !== "legacy" && (
        <Field label="Payroll cutoff day" hint="Final day of the earning period, including overtime. For example, 15 covers the previous month's 16th through this month's 15th. Leave blank for calendar months.">{(id) => (
          <Input id={id} type="number" min={1} max={31} value={parsed?.cutoff_day ?? ""}
            onChange={(e) => update({ cutoff_day: e.target.value ? Math.max(1, Math.min(31, Number(e.target.value))) : undefined })} />
        )}</Field>
      )}
      {(kind === "nth_weekday" || kind === "weekly") && (
        <Field label="Weekday">{(id) => (
          <Select id={id} value={String(parsed?.weekday ?? 4)}
            onChange={(e) => update({ weekday: Number(e.target.value) })}>
            {WEEKDAYS.map((day, index) => <option key={day} value={index}>{day}</option>)}
          </Select>
        )}</Field>
      )}
      {kind === "legacy" && (
        <p className="text-[12.5px] text-fg-subtle">
          Existing rule: {paydayLabel(value)}. Leave unchanged to preserve it, or choose a new rule above.
        </p>
      )}
    </div>
  );
}

function employmentBadge(e: Employment): { label: string; tone: BadgeTone } {
  if (!e.end_date) return { label: "active", tone: "success" };
  return e.end_date < toISODate(new Date())
    ? { label: `ended ${formatSmartDate(e.end_date)}`, tone: "neutral" }
    : { label: `ends ${formatSmartDate(e.end_date)}`, tone: "warning" };
}

const RUN_TONE: Record<RunStatus, BadgeTone> = {
  forecast: "info", reconciled: "success", corrected: "neutral",
};
const KIND_LABEL: Record<string, string> = {
  base_salary: "Base salary", overtime: "Overtime", bonus: "Bonus",
  allowance: "Allowance", unpaid_leave: "Unpaid leave", pension: "Pension",
  tax: "Tax", ni: "National Insurance", student_loan: "Student loan",
  noncash: "Non-cash share award",
};
const JURISDICTION: Record<string, string> = {
  england_wales: "England & Wales", scotland: "Scotland", northern_ireland: "Northern Ireland",
};
function runAmounts(run: Run) {
  // Authoritative totals come from the API: baseline run fields plus signed
  // component deltas — legacy partial component lists can't understate pay.
  return {
    forecastGross: run.gross_pence,
    forecastNet: run.net_pence,
    actualGross: run.actual_gross_pence ?? null,
    actualNet: run.actual_net_pence ?? null,
  };
}

function activeRuns(runs: Run[]) {
  const superseded = new Set(
    runs.map((run) => run.corrects_id).filter((id): id is number => id !== null));
  return runs.filter((run) => run.status !== "corrected" && !superseded.has(run.id));
}

export function Salary() {
  const ready = useReady();
  const [params] = useSearchParams();
  const [rev, setRev] = useState(0);
  const [tab, setTab] = useState<"employers" | "breakdown" | "worklog">(params.has("run_id") ? "breakdown" : "employers");
  const [addingEmp, setAddingEmp] = useState(false);
  const [year, setYear] = useState(String(new Date().getFullYear()));
  const employments = useApi(() => api.get("/api/v1/employments"), ready, [rev]);
  const profiles = useApi(() => api.get("/api/v1/profiles"), ready);
  const refresh = () => setRev((r) => r + 1);
  const items = employments.data?.items ?? [];
  const today = toISODate(new Date());
  const pieceworks = items.filter((e) => e.employment_type === "piecework"
    && (e.start_date ?? "") <= today
    && (!e.end_date || e.end_date >= today));
  const [workEmploymentId, setWorkEmploymentId] = useState<number | null>(null);
  const piecework = pieceworks.find((e) => e.id === workEmploymentId)
    ?? pieceworks[0];
  const employmentIds = items.map((e) => e.id).join(",");

  const runsAll = useApi(
    () => Promise.all(items.map((e) =>
      api.get("/api/v1/employments/{emp_id}/payroll-runs",
        { path: { emp_id: e.id } }))),
    ready && items.length > 0, [rev, employmentIds]);
  const [openedRunId, setOpenedRunId] = useState<string | null>(null);
  useEffect(() => {
    const runId = params.get("run_id");
    if (!runId || openedRunId === runId) return;
    const target = (runsAll.data ?? []).flat().find(run => String(run.id) === runId);
    if (target) {
      setYear((target.statutory_pay_date ?? target.pay_date).slice(0, 4));
      setOpenedRunId(runId);
    }
  }, [params, runsAll.data, openedRunId]);
  const horizon = (runsAll.data ?? []).flat()
    .reduce<string | null>(
      (m, r) => (m === null || r.pay_date > m ? r.pay_date : m), null);
  return (
    <div>
      <PageHeader
        title="Salaries"
        description="Employers, salary history and pay breakdowns."
        actions={
          <Button variant="primary" onClick={() => setAddingEmp(true)}>
            <Plus /> Add employer
          </Button>
        }
      />
      <div className="mb-5 flex gap-1 border-b border-border">
        {(["employers", "breakdown", ...(piecework ? ["worklog" as const] : [])]).map((t) => (
          <button key={t} type="button" onClick={() => setTab(t as "employers" | "breakdown" | "worklog")}
            className={cn(
              "border-b-2 px-3 py-2 text-[13.5px] font-medium capitalize transition-colors",
              tab === t
                ? "border-accent text-fg"
                : "border-transparent text-fg-muted hover:text-fg")}>
            {t === "employers" ? "Employers" : t === "breakdown" ? "Breakdown" : "Work log"}
          </button>
        ))}
      </div>

      <DataView
        state={{ ...employments, data: items }}
        empty="No employments yet"
        emptyIcon={Briefcase}
        emptyDescription="Add an employer to model salary, deductions and payroll runs."
        emptyAction={<Button variant="primary" onClick={() => setAddingEmp(true)}><Plus /> Add employer</Button>}
        loading={<div className="flex flex-col gap-4">{[0, 1].map((i) => <Skeleton key={i} className="h-48 rounded-xl" />)}</div>}
      >
        {(list) => tab === "employers" ? (
          <EmployersView employments={list} rev={rev} onChanged={refresh} />
        ) : tab === "worklog" && piecework ? (
          <div className="grid gap-3">
            {pieceworks.length > 1 && (
              <Field label="Piecework employer">{(id) => (
                <Select id={id} value={String(piecework.id)}
                  onChange={(e) => setWorkEmploymentId(Number(e.target.value))}>
                  {pieceworks.map((emp) => <option key={emp.id} value={emp.id}>{emp.employer}</option>)}
                </Select>
              )}</Field>
            )}
            <WorkLogView employment={piecework} onChanged={refresh} />
          </div>
        ) : (
          <div className="grid items-start gap-4 xl:grid-cols-2">
            <MonthlyPayrollSummary runs={(runsAll.data ?? []).flat()} year={year} onYearChange={setYear} />
            <div className="grid gap-4">
            {list.map((e) => (
              <EmploymentCard
                key={e.id}
                employment={e}
                profileName={profiles.data?.items.find((p: Profile) => p.id === e.profile_id)?.display_name ?? null}
                rev={rev}
                year={year}
                onRefreshed={runsAll.refetch}
                showSalaryActions={false}
                onChanged={refresh}
              />
            ))}
            </div>
          </div>
        )}
      </DataView>

      <AddEmploymentDialog open={addingEmp} onOpenChange={setAddingEmp}
        profiles={profiles.data?.items ?? []}
        employments={items} onSaved={refresh} />

    </div>
  );
}

function WorkLogView({ employment, onChanged }: {
  employment: Employment;
  onChanged: () => void;
}) {
  const [rev, setRev] = useState(0);
  const deliveries = useApi(
    () => api.get("/api/v1/employments/{emp_id}/deliveries",
      { path: { emp_id: employment.id } }),
    true, [employment.id, rev]);
  const [date, setDate] = useState(toISODate(new Date()));
  const [hours, setHours] = useState("");
  const [hourlyRate, setHourlyRate] = useState("");
  const [tips, setTips] = useState("");
  const [charges, setCharges] = useState([{ amount: "", label: "" }]);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const valid = Boolean(date && (Number(hours) > 0 || charges.some((c) => Number(c.amount) >= 0 && c.amount !== "")));
  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    if (!valid) return;
    setBusy(true);
    const request = editingId === null
      ? api.post("/api/v1/employments/{emp_id}/deliveries", {
        path: { emp_id: employment.id },
        body: {
          work_date: date,
          hours: hours || "0",
          hourly_rate: hourlyRate || null,
          deliveries: 0,
          tips: tips || null,
          charges: charges.filter((c) => c.amount !== "").map((c) => ({
            amount: c.amount, label: c.label || null,
          })),
        },
      })
      : api.patch("/api/v1/employments/{emp_id}/deliveries/{entry_id}", {
        path: { emp_id: employment.id, entry_id: editingId },
        body: {
          work_date: date,
          hours: hours || "0",
          hourly_rate: hourlyRate || null,
          deliveries: 0,
          tips: tips || null,
          charges: charges.filter((c) => c.amount !== "").map((c) => ({
            amount: c.amount, label: c.label || null,
          })),
        },
      });
    request
      .then(() => {
        toast.success(editingId === null ? "Work shift added" : "Work shift updated");
        setEditingId(null);
        setHours(""); setHourlyRate(""); setTips("");
        setCharges([{ amount: "", label: "" }]);
        setRev((value) => value + 1);
        onChanged();
      }).catch((err: Error) => toast.error(err.message))
      .finally(() => setBusy(false));
  };
  const edit = (row: Delivery) => {
    setEditingId(row.id);
    setDate(row.work_date);
    setHours(String(row.hours));
    setHourlyRate(String(row.hourly_rate_pence / 100));
    setTips(String(row.tips_pence / 100));
    setCharges(row.charges.length
      ? row.charges.map((charge) => ({
        amount: String(charge.amount_pence / 100), label: charge.label ?? "",
      }))
      : [{ amount: "", label: "" }]);
  };
  const remove = (row: Delivery) => api.delete(
    "/api/v1/employments/{emp_id}/deliveries/{entry_id}", {
      path: { emp_id: employment.id, entry_id: row.id },
    }).then(() => {
      toast.success("Work shift removed");
      setRev((value) => value + 1);
      onChanged();
    }).catch((err: Error) => toast.error(err.message));
  return (
    <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
      <Panel title={`Work log — ${employment.employer}`}
        description="Record the hourly base and each delivery charge. Logged work is not treated as a recurring forecast.">
        <form onSubmit={submit} className="grid gap-3">
          <Field label="Work date">{(id) => <Input id={id} required type="date" value={date} onChange={(e) => setDate(e.target.value)} />}</Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Hours">{(id) => <Input id={id} inputMode="decimal" value={hours} onChange={(e) => setHours(e.target.value)} />}</Field>
            <Field label="Hourly rate (£)">{(id) => <Input id={id} inputMode="decimal" value={hourlyRate} onChange={(e) => setHourlyRate(e.target.value)} />}</Field>
          </div>
          <Field label="Tips (£)" hint="Optional, kept separate from delivery charges.">{(id) => <Input id={id} inputMode="decimal" value={tips} onChange={(e) => setTips(e.target.value)} />}</Field>
          <div className="grid gap-2">
            <span className="text-[13px] font-medium">Delivery charges</span>
            {charges.map((charge, index) => (
              <div key={index} className="grid grid-cols-[1fr_1fr_auto] gap-2">
                <Input aria-label={`Charge ${index + 1} amount`} inputMode="decimal"
                  placeholder="Amount (£)" value={charge.amount}
                  onChange={(e) => setCharges((rows) => rows.map((row, i) => i === index ? { ...row, amount: e.target.value } : row))} />
                <Input aria-label={`Charge ${index + 1} label`} placeholder="Label (optional)"
                  value={charge.label}
                  onChange={(e) => setCharges((rows) => rows.map((row, i) => i === index ? { ...row, label: e.target.value } : row))} />
                <Button type="button" variant="ghost" size="icon-sm" aria-label={`Remove charge ${index + 1}`}
                  onClick={() => setCharges((rows) => rows.length === 1 ? rows : rows.filter((_, i) => i !== index))}>×</Button>
              </div>
            ))}
            <Button type="button" size="sm" variant="ghost"
              onClick={() => setCharges((rows) => [...rows, { amount: "", label: "" }])}>Add delivery charge</Button>
          </div>
          <Button type="submit" variant="primary" disabled={!valid || busy}>
            {busy ? "Saving…" : editingId === null ? "Add shift" : "Save shift"}
          </Button>
          {editingId !== null && <Button type="button" variant="ghost"
            onClick={() => { setEditingId(null); setHours(""); setHourlyRate(""); setTips(""); setCharges([{ amount: "", label: "" }]); }}>
            Cancel edit
          </Button>}
        </form>
      </Panel>
      <Panel title="Recorded shifts" description="Imported shifts are marked for review and retain their source amount.">
        <DataView state={{ ...deliveries, data: deliveries.data ?? [] }}
          empty="No work logged yet" loading={<Skeleton className="h-24 rounded-xl" />}>
          {(rows) => <ul className="divide-y divide-border">
            {[...rows].reverse().map((row: Delivery) => (
              <li key={row.id} className="flex items-center justify-between gap-3 py-2 text-[13px]">
                <span><span className="block font-medium">{formatSmartDate(row.work_date)}</span>
                  <span className="text-[12px] text-fg-subtle">{row.hours}h · {row.charges?.length ?? 0} charges · <Money pence={Math.round(Number(row.hours) * row.hourly_rate_pence) + (row.tips_pence ?? 0) + row.charges.reduce((sum, charge) => sum + charge.amount_pence, 0)} /></span></span>
                <span className="flex items-center gap-1">
                  <Button size="sm" variant="ghost" onClick={() => edit(row)}>Edit</Button>
                  <Button size="sm" variant="ghost" onClick={() => remove(row)}>Delete</Button>
                {row.needs_review && <Badge tone="warning">needs review</Badge>}
                </span>
              </li>
            ))}
          </ul>}
        </DataView>
      </Panel>
    </div>
  );
}

function MonthlyPayrollSummary({ runs, year, onYearChange }: {
  runs: Run[]; year: string; onYearChange: (year: string) => void;
}) {
  const groups = new Map<string, Run[]>();
  for (const run of activeRuns(runs)) {
    const key = (run.statutory_pay_date ?? run.pay_date).slice(0, 7);
    groups.set(key, [...(groups.get(key) ?? []), run]);
  }
  const years = [...new Set([year, String(new Date().getFullYear()),
    ...[...groups.keys()].map(key => key.slice(0, 4))])].sort().reverse();
  const months = [...groups.entries()].filter(([key]) => key.startsWith(year))
    .sort(([a], [b]) => b.localeCompare(a));
  return (
    <section aria-label="Monthly payroll summary" className="min-w-0 rounded-xl border border-border bg-surface">
      <div className="flex items-center justify-between gap-4 border-b border-border p-4">
        <div><h2 className="text-sm font-semibold">Monthly payroll</h2>
          <p className="text-xs text-fg-subtle">All employers · grouped by pay month</p></div>
        <Select aria-label="Payroll year" value={year} onChange={e => onYearChange(e.target.value)} className="w-28">
          {years.map(value => <option key={value} value={value}>{value}</option>)}
        </Select>
      </div>
      <div className="overflow-x-auto"><table className="ff-table w-full text-[13px]">
        <thead><tr className="border-b border-border text-left text-xs text-fg-subtle">
          <th className="p-3 font-medium">Month</th><th className="p-3 text-right font-medium">Gross</th>
          <th className="p-3 text-right font-medium">Net</th><th className="p-3 font-medium">Status</th>
        </tr></thead>
        <tbody>{months.map(([month, monthRuns]) => {
          const totals = monthRuns.reduce((sum, run) => {
            const values = runAmounts(run);
            return {gross:sum.gross + (values.actualGross ?? values.forecastGross),
              net:sum.net + (values.actualNet ?? values.forecastNet),
              actual:sum.actual + (values.actualNet !== null ? 1 : 0)};
          }, {gross:0, net:0, actual:0});
          const mixed = totals.actual > 0 && totals.actual < monthRuns.length;
          return <tr key={month} className="border-b border-border last:border-0">
            <td className="p-3 font-medium">{month}</td>
            <td className="p-3 text-right"><Money pence={totals.gross} /></td>
            <td className="p-3 text-right font-medium"><Money pence={totals.net} /></td>
            <td className="p-3"><Badge tone={mixed ? "warning" : totals.actual ? "success" : "info"}>
              {mixed ? "mixed actual / forecast" : totals.actual ? "actual" : "forecast"}
            </Badge></td>
          </tr>;
        })}</tbody>
      </table></div>
      {!months.length && <p className="p-4 text-sm text-fg-subtle">No payroll for {year}.</p>}
    </section>
  );
}
/** Employers tab: 50/50 — employer list left, the selected
 * employer's salary history and settings right. */
function EmployersView({ employments, rev, onChanged }: {
  employments: Employment[];
  rev: number;
  onChanged: () => void;
}) {
  const [params] = useSearchParams();
  const [selId, setSelId] = useState<number | null>(null);
  const sel = employments.find((e) => e.id === (selId ?? Number(params.get("employment_id"))))
    ?? employments.find((e) => !e.end_date) ?? employments[0];
  const [ending, setEnding] = useState(false);
  const [endDate, setEndDate] = useState("");
  const [deleting, setDeleting] = useState(false);
  const remove = (e: Employment) =>
    api.delete("/api/v1/employments/{emp_id}", { path: { emp_id: e.id } })
      .then(() => { toast.success(`Removed ${e.employer}`); setDeleting(false); onChanged(); })
      .catch((err: Error) => toast.error(err.message));
  const saveEnd = (e: Employment) =>
    api.patch("/api/v1/employments/{emp_id}", {
      path: { emp_id: e.id }, body: { end_date: endDate || null } })
      .then(() => { toast.success(`${e.employer} ends ${endDate}`); setEnding(false); onChanged(); })
      .catch((err: Error) => toast.error(err.message));

  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <Panel flush>
        <ul className="divide-y divide-border">
          {employments.map((e) => (
            <li key={e.id} id={`employment-${e.id}`}>
              <button type="button" onClick={() => setSelId(e.id)}
                className={cn(
                  "flex w-full items-center gap-3 px-4 py-3 text-left transition-colors",
                  sel?.id === e.id ? "bg-surface-2/60" : "hover:bg-surface-2/40")}>
                <IconTile icon={Briefcase} label={e.employer} />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-[14px] font-medium">{e.employer}</span>
                  <span className="block text-[12px] text-fg-subtle">
                    {e.contracted_hours}h/week
                  </span>
                </span>
                <Badge tone={employmentBadge(e).tone}>{employmentBadge(e).label}</Badge>
              </button>
            </li>
          ))}
        </ul>
      </Panel>
      {sel && (
        <EmployerDetail key={sel.id} employment={sel} ending={ending}
          endDate={endDate} setEndDate={setEndDate}
          onEnding={() => { setEndDate(sel.end_date ?? ""); setEnding(true); }}
          onCancelEnd={() => setEnding(false)}
          onSaveEnd={() => saveEnd(sel)}
          onDelete={() => setDeleting(true)} rev={rev} onChanged={onChanged} />
      )}
      {sel && deleting && (
        <Dialog open onOpenChange={(open) => { if (!open) setDeleting(false); }}
          title={`Delete ${sel.employer}?`}
          description="This removes the employment and its salary history. Employers with payroll history must be ended instead."
          footer={<>
            <Button variant="ghost" onClick={() => setDeleting(false)}>Cancel</Button>
            <Button variant="primary" onClick={() => remove(sel)}>Delete employment</Button>
          </>}>
          <p className="text-[13px]">Confirm that you want to permanently remove this employer.</p>
        </Dialog>
      )}
    </div>
  );
}

function TaxCodeDialog({ employment, onClose, onSaved }: {
  employment: Employment; onClose: () => void; onSaved: () => void;
}) {
  const [code, setCode] = useState("");
  const [date, setDate] = useState(toISODate(new Date()));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return <Dialog open onOpenChange={(open) => { if (!open) onClose(); }} title={`Tax code — ${employment.employer}`}
    description="Record the tax code and the date it becomes effective."
    footer={<><Button variant="ghost" onClick={onClose}>Cancel</Button><Button type="submit" form="ff-tax-code" variant="primary" disabled={busy || !code.trim() || !date}>Save tax code</Button></>}>
    <form id="ff-tax-code" className="grid gap-4" onSubmit={(event) => {
      event.preventDefault(); setBusy(true); setError(null);
      void api.post("/api/v1/employments/{emp_id}/tax-code-revisions", {
        path: { emp_id: employment.id }, body: { tax_code: code.trim(), effective_date: date },
      }).then(() => { onSaved(); onClose(); }).catch((err: Error) => { setError(err.message); setBusy(false); });
    }}>
      <Field label="Tax code">{(id) => <Input id={id} required value={code} onChange={(e) => setCode(e.target.value)} placeholder="1257L" />}</Field>
      <Field label="Effective from">{(id) => <Input id={id} required type="date" value={date} onChange={(e) => setDate(e.target.value)} />}</Field>
      {error && <p role="alert">{error}</p>}
    </form>
  </Dialog>;
}

function EmployerDetail({ employment: e, ending, endDate, setEndDate,
  onEnding, onCancelEnd, onSaveEnd, onDelete, rev, onChanged }: {
  employment: Employment;
  ending: boolean; endDate: string;
  setEndDate: (v: string) => void;
  onEnding: () => void; onCancelEnd: () => void;
  onSaveEnd: () => void; onDelete: () => void;
  rev: number;
  onChanged: () => void;
}) {
  const revisions = useApi(
    () => api.get("/api/v1/employments/{emp_id}/salary-revisions",
      { path: { emp_id: e.id } }),
    true, [e.id, rev]);
  const taxCodes = useApi(
    () => api.get("/api/v1/employments/{emp_id}/tax-code-revisions", { path: { emp_id: e.id } }),
    e.deduction_mode !== "gross_only", [e.id, rev]);
  const accounts = useAccounts(rev);
  const [taxOpen, setTaxOpen] = useState(false);
  const effectiveOn = e.start_date && e.start_date > toISODate(new Date()) ? e.start_date : toISODate(new Date());
  const active = !e.end_date || e.end_date >= toISODate(new Date());
  const missingSalary = e.employment_type !== "piecework" && revisions.data !== null && !revisions.data.some((r) => r.effective_date <= effectiveOn && r.annual_salary_pence > 0);
  const missingTax = e.deduction_mode !== "gross_only" && taxCodes.data !== null && !taxCodes.data.some((r) => r.effective_date <= effectiveOn);
  const missingAccount = accounts.data !== null && !accounts.data.items.some((a) => a.id === e.paid_into_account_id && !a.archived);
  const [editingRev, setEditingRev] = useState<SalaryRevision | null>(null);
  const [salaryOpen, setSalaryOpen] = useState(false);
  const [bonusOpen, setBonusOpen] = useState(false);


  const [editing, setEditing] = useState(false);
  const [endConfirmed, setEndConfirmed] = useState(false);
  const revs = [...(revisions.data ?? [])].sort(
    (a, b) => b.effective_date.localeCompare(a.effective_date));
  const removeRevision = (r: SalaryRevision) =>
    api.delete("/api/v1/employments/{emp_id}/salary-revisions/{rev_id}",
      { path: { emp_id: e.id, rev_id: r.id } })
      .then(() => {
        undoToast(`Salary of ${formatPence(r.annual_salary_pence)} removed`, () =>
          api.post("/api/v1/employments/{emp_id}/salary-revisions", {
            path: { emp_id: e.id },
            body: {
              effective_date: r.effective_date,
              annual_salary: String(r.annual_salary_pence / 100),
              shares_owned: r.shares_owned ?? "0",
              notes: r.notes,
            },
          }).then(onChanged));
        onChanged();
      })
      .catch((err: Error) => toast.error(err.message));

  return (
    <Panel>
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="text-[16px] font-semibold">{e.employer}</h2>
          <p className="mt-0.5 text-[12.5px] text-fg-subtle">
            {JURISDICTION[e.jurisdiction] ?? e.jurisdiction} · {e.contracted_hours}h/week
            {e.payday_rule ? ` · ${paydayLabel(e.payday_rule)}` : ""}
            {e.end_date ? ` · ${employmentBadge(e).label}` : ""}
          </p>
          {e.deduction_mode === "gross_only" && (
            <Badge tone="warning" className="mt-2">gross-only — tax is not estimated</Badge>
          )}
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="icon-sm" variant="ghost"
            aria-label={`Edit ${e.employer}`} onClick={() => setEditing(true)}><Pencil /></Button>
          {!ending && !e.end_date && (
            <Button size="sm" variant="secondary" onClick={onEnding}>End employment</Button>
          )}
          <Button size="sm" variant="secondary" onClick={() => setSalaryOpen(true)}>New salary</Button>
          <Button size="sm" variant="secondary" onClick={() => setBonusOpen(true)}>Add bonus</Button>
          <Button size="icon-sm" variant="ghost" aria-label={`Delete ${e.employer}`}
            onClick={onDelete}><Trash2 /></Button>
        </div>
      </div>
      {active && (
        <div className="mt-3 space-y-2 text-[13px]">
          {e.employment_type === "piecework" && <p>Piecework income appears when shifts or payroll runs are recorded; future shifts are not assumed.</p>}
          {revisions.error && <p role="alert">Salary setup could not be checked. <button onClick={revisions.refetch}>Retry</button></p>}
          {taxCodes.error && <p role="alert">Tax-code setup could not be checked. <button onClick={taxCodes.refetch}>Retry</button></p>}
          {accounts.error && <p role="alert">Paid-into account could not be checked. <button onClick={accounts.refetch}>Retry</button></p>}
          {missingSalary && <p>Missing salary effective on {effectiveOn}. <button className="underline" onClick={() => setSalaryOpen(true)}>Add salary</button></p>}
          {missingTax && <p>Missing tax code effective on {effectiveOn}; PAYE payday estimates are unavailable. <button className="underline" onClick={() => setTaxOpen(true)}>Add tax code</button></p>}
          {!e.payday_rule && <p>Missing payday rule. <button className="underline" onClick={() => setEditing(true)}>Set payday</button></p>}
          {missingAccount && <p>Missing active paid-into account. <button className="underline" onClick={() => setEditing(true)}>Choose salary account</button></p>}
        </div>
      )}
      {taxOpen && <TaxCodeDialog employment={e} onClose={() => setTaxOpen(false)} onSaved={onChanged} />}
      {ending && (
        <div className="mt-3 flex flex-wrap items-end gap-2 rounded-lg border border-border bg-surface-2/40 p-3">
          <Field label="Last day of employment">{(id) => (
            <Input id={id} type="date" value={endDate}
              onChange={(ev) => setEndDate(ev.target.value)} />
          )}</Field>
          <label className="flex items-center gap-2 text-[12px]">
            <input type="checkbox" checked={endConfirmed}
              onChange={(ev) => setEndConfirmed(ev.target.checked)} />
            Confirm this is the last day of employment
          </label>
          <Button size="sm" variant="primary" disabled={!endDate || !endConfirmed}
            onClick={onSaveEnd}>Save end date</Button>
          <Button size="sm" variant="ghost" onClick={onCancelEnd}>Cancel</Button>
        </div>
      )}
      <h3 className="mt-4 text-[12px] font-medium uppercase tracking-wide text-fg-subtle">Salary history</h3>
      <ul className="mt-1.5 flex flex-col gap-1 text-[13px]">
        {revs.map((r, i) => (
          <li key={r.id} className="flex items-baseline gap-1.5">
            <Money pence={r.annual_salary_pence}
              className={i === 0 ? "font-semibold" : "text-fg-muted"} />
            <span className="text-fg-subtle">
              from {formatSmartDate(r.effective_date)} · {r.shares_owned ?? "0"} shares
              {r.notes && !r.notes.startsWith("{") ? ` · ${r.notes}` : ""}
            </span>
            <span className="flex items-center gap-0.5">
              <Button variant="ghost" size="icon-sm"
                aria-label={`Edit salary from ${formatSmartDate(r.effective_date)}`}
                onClick={() => setEditingRev(r)}><Pencil /></Button>
              {revs.length > 1 && (
                <Button variant="ghost" size="icon-sm"
                  aria-label={`Delete salary from ${formatSmartDate(r.effective_date)}`}
                  onClick={() => removeRevision(r)}><Trash2 /></Button>
              )}
            </span>
          </li>
        ))}
        {revs.length === 0 && !revisions.loading && (
          <li className="text-fg-subtle">No salary recorded yet.</li>
        )}
      </ul>
      {bonusOpen && <BonusDialog employmentId={e.id} employer={e.employer} sharePaymentMethod={e.share_payment_method ?? "payroll_cash"} onClose={() => setBonusOpen(false)} onSaved={onChanged} />}
      <SalaryBonuses hideAdd employmentId={e.id} employer={e.employer} sharePaymentMethod={e.share_payment_method ?? "payroll_cash"} rev={rev} onChanged={onChanged} />
      {salaryOpen && (
        <SalaryRevisionDialog employment={e}
          onOpenChange={(o) => { if (!o) setSalaryOpen(false); }}
          onSaved={onChanged} />
      )}
      {editingRev && (
        <SalaryRevisionDialog employment={e} existing={editingRev}
          onOpenChange={(o) => { if (!o) setEditingRev(null); }}
          onSaved={onChanged} />
      )}
      {editing && (
        <EditEmploymentDialog employment={e}
          onOpenChange={(o) => { if (!o) setEditing(false); }}
          onSaved={onChanged} />
      )}
    </Panel>
  );
}

/** Edit an employment's own details — name, contracted hours and
 * end date (clearable, e.g. resuming after a mistaken end). Salary
 * figures stay in the dated revision history above. */
type SalaryPolicy = "annual_daily" | "equal_monthly";
type RoundingMethod = "per_entry" | "by_rate";

function CalculationFields({ salary, rounding, onSalary, onRounding }: {
  salary: SalaryPolicy; rounding: RoundingMethod;
  onSalary: (value: SalaryPolicy) => void; onRounding: (value: RoundingMethod) => void;
}) {
  return <>
    <Field label="Salary calculation" hint="Choose the method used by your employer.">{id => (
      <Select id={id} value={salary} onChange={ev => onSalary(ev.target.value as SalaryPolicy)}>
        <option value="annual_daily">Annual salary / 365 days (existing method)</option>
        <option value="equal_monthly">Equal monthly instalments (annual / 12)</option>
      </Select>
    )}</Field>
    <Field label="Overtime rounding method"
      hint={rounding === "by_rate"
        ? "Combine approved hours at each exact rate per pay period. Round each total to the nearest penny, with half pennies rounded up."
        : "Drop fractions of a penny on each entry before adding them up."}>{id => (
      <Select id={id} value={rounding} onChange={ev => onRounding(ev.target.value as RoundingMethod)}>
        <option value="per_entry">Per entry (existing method)</option>
        <option value="by_rate">Aggregated by hourly rate</option>
      </Select>
    )}</Field>
    <p className="text-xs text-fg-muted">Changes update open forecasts automatically. Protected payroll stays unchanged.</p>
  </>;
}

function EditEmploymentDialog({ employment: e, onOpenChange, onSaved }: {
  employment: Employment;
  onOpenChange: (o: boolean) => void;
  onSaved: () => void;
}) {
  const [employer, setEmployer] = useState(e.employer);
  const [rounding, setRounding] = useState<RoundingMethod>(e.overtime_rounding ?? "per_entry");
  const [hours, setHours] = useState(String(e.contracted_hours));
  const [salaryPolicy, setSalaryPolicy] = useState<"annual_daily" | "equal_monthly">(e.salary_policy === "equal_monthly" ? "equal_monthly" : "annual_daily");
  const [endDate, setEndDate] = useState(e.end_date ?? "");
  const [paydayRule, setPaydayRule] = useState(e.payday_rule ?? "");
  const [paidInto, setPaidInto] = useState(
    e.paid_into_account_id != null ? String(e.paid_into_account_id) : "");
  const [employmentType, setEmploymentType] = useState<"salaried" | "piecework">(
    e.employment_type === "piecework" ? "piecework" : "salaried");
  const [sharePaymentMethod, setSharePaymentMethod] = useState<SharePaymentMethod>(e.share_payment_method ?? "payroll_cash");
  const [deductionMode, setDeductionMode] = useState<"paye" | "gross_only">(
    e.deduction_mode === "gross_only" ? "gross_only" : "paye");
  const [busy, setBusy] = useState(false);
  const accounts = useAccounts();
  const valid = employer.trim() && Number(hours) > 0;
  const submit = (ev: React.FormEvent) => {
    ev.preventDefault();
    if (!valid) return;
    setBusy(true);
    api.patch("/api/v1/employments/{emp_id}", {
      path: { emp_id: e.id },
      body: {
        employer: employer.trim(),
        contracted_hours: hours,
        salary_policy: salaryPolicy,
        overtime_rounding: rounding,
        end_date: endDate || null,
        payday_rule: paydayRule || null,
        paid_into_account_id: paidInto ? Number(paidInto) : null,
        employment_type: employmentType,
        deduction_mode: deductionMode,
        share_payment_method: sharePaymentMethod,
      },
    })
      .then(() => { toast.success(`${e.employer} updated`); onSaved(); onOpenChange(false); })
      .catch((err: Error) => { toast.error(err.message); setBusy(false); });
  };
  return (
    <Dialog open onOpenChange={onOpenChange} title={`Edit ${e.employer}`}
      description="Correct the employer name, contracted hours or the end date. Salary figures live in the dated history below."
      footer={<>
        <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
        <Button variant="primary" type="submit" form="ff-edit-emp"
          disabled={!valid || busy}>{busy ? "Saving…" : "Save changes"}</Button>
      </>}>
      <form id="ff-edit-emp" onSubmit={submit} className="grid gap-4">
        <Field label="Employer">{(id) => (
          <Input id={id} autoFocus value={employer}
            onChange={(ev) => setEmployer(ev.target.value)} />
        )}</Field>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Contracted hours / week">{(id) => (
            <Input id={id} inputMode="decimal" value={hours}
              onChange={(ev) => setHours(ev.target.value.trim())} />
          )}</Field>
          <Field label="End date" hint="Blank = still employed.">{(id) => (
            <Input id={id} type="date" value={endDate}
              onChange={(ev) => setEndDate(ev.target.value)} />
          )}</Field>
        </div>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Employment type">{(id) => (
            <Select id={id} value={employmentType}
              onChange={(ev) => setEmploymentType(ev.target.value as "salaried" | "piecework")}>
              <option value="salaried">Salaried</option>
              <option value="piecework">Piecework</option>
            </Select>
          )}</Field>
          <Field label="Tax deduction mode"
            hint="Gross-only is not tax exempt; record actual tax manually.">{(id) => (
            <Select id={id} value={deductionMode}
              onChange={(ev) => setDeductionMode(ev.target.value as "paye" | "gross_only")}>
              <option value="paye">PAYE</option>
              <option value="gross_only">Gross-only / cash in hand</option>
            </Select>
          )}</Field>
        </div>
        <SharePaymentPicker value={sharePaymentMethod} onChange={setSharePaymentMethod} />

        <CalculationFields salary={salaryPolicy} rounding={rounding}
          onSalary={setSalaryPolicy} onRounding={setRounding} />
        <PaydayPicker value={paydayRule} onChange={setPaydayRule} />
        <Field label="Paid into"
          hint="The account salary lands in — required for paydays to appear in that account's forecast.">{(id) => (
          <Select id={id} value={paidInto}
            onChange={(ev) => setPaidInto(ev.target.value)}>
            <option value="">Not set</option>
            {(accounts.data?.items ?? []).map((a) => (
              <option key={a.id} value={a.id}>{a.name}</option>
            ))}
          </Select>
        )}</Field>
      </form>
    </Dialog>
  );
}

function EmploymentCard({ employment: e, profileName, rev, year, onRefreshed, showSalaryActions = true, onChanged }: {
  employment: Employment;
  profileName: string | null;
  rev: number;
  year: string;
  onRefreshed: () => void;
  showSalaryActions?: boolean;
  onChanged: () => void;
}) {
  const [params] = useSearchParams();
  const salary = useApi(
    () => api.get("/api/v1/employments/{emp_id}/salary",
      { path: { emp_id: e.id }, query: { on: toISODate(new Date()) } }),
    true, [e.id, rev]);
  const runs = useApi(
    () => api.get("/api/v1/employments/{emp_id}/payroll-runs",
      { path: { emp_id: e.id } }),
    true, [e.id, rev]);
  const [reconciling, setReconciling] = useState<Run | null>(null);
  const [payslipRun, setPayslipRun] = useState<Run | null>(null);
  const [salaryOpen, setSalaryOpen] = useState(false);
  const automation = useApi(async () => {
    const result = await api.post("/api/v1/employments/{emp_id}/refresh-payroll", {path:{emp_id:e.id}});
    runs.refetch();
    onRefreshed();
    return result;
  }, getProfileId() === null || getProfileId() === e.profile_id, [e.id, rev]);
  const active = activeRuns(runs.data ?? []);
  const visible = (run: Run) => (run.statutory_pay_date ?? run.pay_date).startsWith(year);
  const linked = (run: Run) => params.get("run_id") === String(run.id);
  const sorted = (runs.data ?? []).filter(run => visible(run) && (active.includes(run) || linked(run)))
    .sort((a,b) => b.pay_date.localeCompare(a.pay_date));
  const history = (runs.data ?? []).filter(run => visible(run) && !active.includes(run) && !linked(run));

  return (
    <Panel flush>
      <div className="flex flex-wrap items-center gap-3 px-4 py-3.5">
        <IconTile icon={Briefcase} label={e.employer} size="lg" />
        <div className="min-w-0 flex-1">
          <p className="text-[15px] font-semibold">{e.employer}</p>
          <p className="text-[12.5px] text-fg-subtle">
            {profileName ?? "—"} · {JURISDICTION[e.jurisdiction] ?? e.jurisdiction} · {e.contracted_hours}h/week
            {e.payday_rule ? ` · ${paydayLabel(e.payday_rule)}` : ""}
          </p>
          {e.deduction_mode === "gross_only" && (
            <Badge tone="warning" className="mt-2">gross-only — tax is not estimated</Badge>
          )}
        </div>
        <div className="flex items-center gap-5">
          {showSalaryActions && salary.data && (
            <div className="text-right">
              <p className="tnum text-[17px] font-semibold"><Money pence={salary.data.annual_salary_pence} /></p>
              <p className="text-[11.5px] text-fg-subtle">per year · {formatPence(salary.data.hourly_rate_pence)}/hr</p>
            </div>
          )}
          {showSalaryActions && (
            <Button size="sm" variant="secondary" onClick={() => setSalaryOpen(true)}>
              New salary
            </Button>
          )}


        </div>
      </div>

      <div className="border-t border-border">
        {automation.error && <ErrorState message={automation.error} onRetry={automation.refetch} />}
        {!!automation.data?.issues?.length && <p role="status" className="px-4 py-2 text-xs text-warning">{automation.data.issues.join(" · ")}</p>}
        {runs.error && <ErrorState message={runs.error} onRetry={runs.refetch} />}
        {runs.error && !(runs.data?.length) ? null : (runs.data ?? []).length === 0 ? (
          <p className="px-4 py-6 text-center text-[13px] text-fg-subtle">
            {runs.loading ? "Loading runs…" : "No payroll runs yet. Payday estimates use the employer’s salary, tax code and payday settings."}
          </p>
        ) : (
          <div className="overflow-x-auto">
          <table className="ff-table w-full text-[13.5px]">
            <thead className="text-left text-[12px] text-fg-subtle">
              <tr className="h-9 border-b border-border">
                <th className="w-8 pl-4"><span className="sr-only">Expand</span></th>
                <th className="px-3 font-medium">Pay date</th>
                <th className="px-3 text-right font-medium">Net</th>
                <th className="px-3 font-medium">Status</th>
                <th className="w-px pr-4"><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {sorted.map((r) => (
                <RunRow key={r.id} run={r} empId={e.id}
                  onReconcile={() => setReconciling(r)}
                  onPayslip={() => setPayslipRun(r)} />
              ))}
            </tbody>
          </table>
          </div>
        )}
      </div>

      {!!history.length && <details className="border-t border-border p-4">
        <summary className="cursor-pointer text-xs text-fg-muted">Earlier versions and withdrawn forecasts ({history.length})</summary>
        <div className="mt-3 overflow-x-auto"><table className="ff-table w-full text-[13px]"><tbody>
          {history.map(run => <RunRow key={run.id} run={run} empId={e.id}
            onReconcile={() => setReconciling(run)} onPayslip={() => setPayslipRun(run)} />)}
        </tbody></table></div>
      </details>}
      {reconciling && (
        <ReconcileDialog
          run={reconciling}
          empId={e.id}
          grossOnly={e.deduction_mode === "gross_only"}
          onOpenChange={(o) => { if (!o) setReconciling(null); }}
          onSaved={onChanged}
        />
      )}
      {payslipRun && (
        <PayslipDialog run={payslipRun} empId={e.id}
          grossOnly={e.deduction_mode === "gross_only"}
          onOpenChange={(open) => { if (!open) setPayslipRun(null); }}
          onSaved={onChanged} />
      )}
      {salaryOpen && (
        <SalaryRevisionDialog
          employment={e}
          onOpenChange={(o) => { if (!o) setSalaryOpen(false); }}
          onSaved={onChanged}
        />
      )}
    </Panel>
  );
}

function upliftedSalaryPence(base: number, percent: string): number | null {
  if (!Number.isSafeInteger(base) || base < 0 || !/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(percent)) return null;
  const [whole, fraction = ""] = percent.split(".");
  const rate = BigInt((whole ?? "") + fraction);
  if (rate === 0n) return null;
  const scale = 100n * 10n ** BigInt(fraction.length);
  const total = BigInt(base) * (scale + rate);
  const pennies = total / scale;
  const twiceRemainder = (total % scale) * 2n;
  // Match Money.mul's half-even rounding at the penny (ADR-0003).
  const roundUp = twiceRemainder > scale || (twiceRemainder === scale && pennies % 2n === 1n);
  const result = Number(roundUp ? pennies + 1n : pennies);
  return Number.isSafeInteger(result) ? result : null;
}

/** Record a salary change effective from a date — a pay rise, a new
 * rate on contract change (issue #296). Revisions are a dated series;
 * the engine picks the one current on any given day. */
function SalaryRevisionDialog({ employment, existing, onOpenChange, onSaved }: {
  employment: Employment;
  existing?: SalaryRevision;
  onOpenChange: (o: boolean) => void;
  onSaved: () => void;
}) {
  const [date, setDate] = useState(
    existing?.effective_date ?? toISODate(new Date()));
  const [method, setMethod] = useState(existing ? "manual" : "");
  const [percent, setPercent] = useState("");
  const [manualPounds, setPounds] = useState(
    existing ? String(existing.annual_salary_pence / 100) : "");
  const revisions = useApi(
    () => api.get("/api/v1/employments/{emp_id}/salary-revisions",
      { path: { emp_id: employment.id } }),
    !existing, [employment.id]);
  const [editedShares, setShares] = useState<string | null>(existing?.shares_owned ?? null);
  const history = [...(revisions.data ?? [])]
    .filter((revision) => revision.effective_date <= date)
    .sort((a, b) => b.effective_date.localeCompare(a.effective_date));
  const base = history.find((revision) => revision.effective_date < date);
  const result = method === "uplift" && base ? upliftedSalaryPence(base.annual_salary_pence, percent) : null;
  const pounds = method === "manual" ? manualPounds : result === null ? "" :
    `${Math.floor(result / 100)}.${String(result % 100).padStart(2, "0")}`;
  const shares = editedShares ?? history[0]?.shares_owned ?? "0";
  const sharesReady = Boolean(existing) || (revisions.data !== null && !revisions.error);
  const [notes, setNotes] = useState(existing?.notes ?? "");
  const [busy, setBusy] = useState(false);
  const valid = sharesReady && date && /^\d+(\.\d{1,2})?$/.test(pounds) && Number(pounds) >= 0
    && /^\d+(\.\d{1,4})?$/.test(shares);
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!valid) return;
    setBusy(true);
    const req = existing
      ? api.patch("/api/v1/employments/{emp_id}/salary-revisions/{rev_id}", {
          path: { emp_id: employment.id, rev_id: existing.id },
          body: {
            effective_date: date,
            annual_salary: pounds,
            shares_owned: shares,
            notes: notes.trim() || null,
          },
        })
      : api.post("/api/v1/employments/{emp_id}/salary-revisions", {
          path: { emp_id: employment.id },
          body: {
            effective_date: date,
            annual_salary: pounds,
            shares_owned: shares,
            notes: notes.trim() || null,
          },
        });
    req
      .then(() => {
        toast.success(`Salary updated from ${formatSmartDate(date)}`);
        onSaved();
        onOpenChange(false);
      })
      .catch((err: Error) => { toast.error(err.message); setBusy(false); });
  };
  return (
    <Dialog open onOpenChange={onOpenChange}
      title={`${existing ? "Edit" : "New"} salary — ${employment.employer}`}
      description={existing
        ? "Correct the figure or the date it took effect. Other dated entries stay as they are."
        : "The annual figure and the date it takes effect. Past salary stays on record."}
      footer={<>
        <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
        <Button variant="primary" type="submit" form="ff-salaryrev"
          disabled={!valid || busy}>
          {busy ? "Saving…" : existing ? "Save changes" : "Save salary"}
        </Button>
      </>}>
      <form id="ff-salaryrev" onSubmit={submit} className="grid gap-4">
        {!existing && revisions.loading && <p role="status" className="text-[13px]">Loading current shareholding…</p>}
        {!existing && revisions.error && <ErrorState message={revisions.error} onRetry={revisions.refetch} />}
        <div className="grid gap-4 sm:grid-cols-2">
          {!existing && <Field label="Salary entry method">{(id) => (
            <Select id={id} required autoFocus value={method} onChange={e => setMethod(e.target.value)}>
              <option value="" disabled>Choose a method</option>
              <option value="manual">Manual entry</option>
              <option value="uplift">Percentage uplift</option>
            </Select>
          )}</Field>}
          {method === "manual" && <Field label="Annual salary (£)">{(id) => (
            <Input id={id} autoFocus={Boolean(existing)} inputMode="decimal" placeholder="e.g. 42000"
              value={manualPounds} onChange={(e) => setPounds(e.target.value.trim())} />
          )}</Field>}
          <Field label="Effective from" hint="The payslip it first appears on.">{(id) => (
            <Input id={id} required type="date" value={date}
              onChange={(e) => setDate(e.target.value)} />
          )}</Field>
        </div>
        {method === "uplift" && <>
          <Field label="Uplift (%)" hint="Enter a positive percentage.">{(id) => (
            <Input id={id} inputMode="decimal" maxLength={32} value={percent}
              onChange={e => setPercent(e.target.value.trim())} />
          )}</Field>
          <div role="status" className="text-sm">
            {date && sharesReady && (base
              ? <p>Base annual salary {formatPence(base.annual_salary_pence)}</p>
              : <p>No salary revision before this date. Choose Manual entry to record a salary.</p>)}
            {result !== null && <p>Resulting annual salary {formatPence(result)}</p>}
          </div>
        </>}
        <Field label="Shares owned" hint="Holding from this date, up to four decimal places. Use a new revision when it changes.">{(id) => (
          <Input id={id} className="min-h-11" inputMode="decimal" disabled={!sharesReady} value={shares} onChange={(e) => setShares(e.target.value.trim())} />
        )}</Field>
        <Field label="Note" hint={'Optional — e.g. "April pay rise".'}>{(id) => (
          <Input id={id} value={notes} onChange={(e) => setNotes(e.target.value)} />
        )}</Field>
      </form>
    </Dialog>
  );
}

function RunRow({ run: r, empId, onReconcile, onPayslip }: {
  run: Run; empId: number; onReconcile: () => void; onPayslip: () => void;
}) {
  const [params] = useSearchParams();
  const [open, setOpen] = useState(params.get("run_id") === String(r.id));
  const detail = useApi(
    () => api.get("/api/v1/employments/{emp_id}/payroll-runs/{run_id}",
      { path: { emp_id: empId, run_id: r.id } }),
    open, [open]);
  const components = groupOvertimeComponents(detail.data?.components ?? r.components ?? []);
  const amounts = runAmounts(r);
  return (
    <>
      <tr id={`payroll_run-${r.id}`}
        className="cursor-pointer border-b border-border hover:bg-surface-2/60"
        onClick={() => setOpen((o) => !o)}
      >
        <td className="pl-3 text-fg-subtle">
          <Button size="icon-sm" variant="ghost" aria-expanded={open}
            aria-label={`${open ? "Hide" : "Show"} payroll details for ${r.pay_date}`}
            onClick={event => {event.stopPropagation(); setOpen(value => !value);}}>
            <ChevronDown className={cn("size-4 transition-transform", open && "rotate-180")} />
          </Button>
        </td>
        <td className="whitespace-nowrap px-3 py-2.5 font-medium">{formatSmartDate(r.pay_date)}</td>
        <td className="tnum whitespace-nowrap px-3 text-right font-medium"><Money pence={amounts.actualNet ?? amounts.forecastNet} /></td>
        <td className="px-3"><Badge tone={RUN_TONE[r.status]}>{r.status}</Badge>
          {r.forecast_stale && <Badge tone="warning">Forecast needs review</Badge>}
          {r.status === "forecast" && r.rule_set_year && r.rule_set_year !== r.tax_year &&
            <span className="block text-[11px] text-warning">using {r.rule_set_year} rules</span>}
        </td>
        <td className="pr-4 text-right">
          <Button size="sm" variant="ghost" onClick={(e) => { e.stopPropagation(); onPayslip(); }}>
            Payslip
          </Button>
        </td>
      </tr>
      {open && (
        <tr className="border-b border-border bg-surface-2/40">
          <td colSpan={5} className="px-4 py-3">
            <p className="mb-3 text-xs text-fg-muted">Earning period: {formatSmartDate(r.period_start)} – {formatSmartDate(r.period_end)} · {r.tax_year}</p>
            <dl className="mb-3 grid grid-cols-2 gap-3 text-xs">
              <div><dt className="text-fg-subtle">Forecast gross</dt><dd><Money pence={amounts.forecastGross} /></dd></div>
              <div><dt className="text-fg-subtle">Forecast net</dt><dd><Money pence={amounts.forecastNet} /></dd></div>
              {amounts.actualGross !== null && <div><dt className="text-fg-subtle">Actual gross</dt><dd><Money pence={amounts.actualGross} /></dd></div>}
              {amounts.actualNet !== null && <div><dt className="text-fg-subtle">Actual net</dt><dd><Money pence={amounts.actualNet} /> · variance <Money pence={amounts.actualNet - amounts.forecastNet} signed /></dd></div>}
            </dl>
            {r.status === "forecast" && <Button size="sm" variant="secondary" className="mb-3" onClick={onReconcile}>Check amounts</Button>}
            {r.statutory_pay_date && r.statutory_pay_date !== r.pay_date && <p className="mb-2 text-xs text-fg-muted">PAYE date: {formatSmartDate(r.statutory_pay_date)} · cash received: {formatSmartDate(r.pay_date)}</p>}
            {r.verified_taxable_pence != null && <p className="mb-2 text-xs text-fg-muted">Verified taxable pay: {formatPence(r.verified_taxable_pence)}{r.verified_ytd_taxable_pence != null ? ` · taxable pay to date: ${formatPence(r.verified_ytd_taxable_pence)}` : ""}{r.verified_ytd_tax_pence != null ? ` · PAYE to date: ${formatPence(r.verified_ytd_tax_pence)}` : ""}</p>}

            {detail.loading ? (
              <Skeleton className="h-16 w-full" />
            ) : components.length === 0 ? (
              <p className="text-[12.5px] text-fg-subtle">No component breakdown recorded.</p>
            ) : (
              <div className="grid gap-1.5 sm:grid-cols-2 lg:grid-cols-3">
                {components.map((c: Component) => (
                  <div key={c.id} className="flex items-center justify-between gap-3 rounded-lg border border-border bg-surface px-3 py-2 text-[12.5px]">
                    <span className="font-medium">{KIND_LABEL[c.kind] ?? c.kind}<span className="block text-[11px] font-normal text-fg-subtle">{c.label}</span></span>
                    <span className="tnum text-right">
                      {c.actual_pence !== null ? (
                        <>
                          <Money pence={c.actual_pence} className="font-medium" />
                          {c.variance_pence !== null && c.variance_pence !== 0 && (
                            <span className="block"><Money pence={c.variance_pence} signed tone="variance" /></span>
                          )}
                        </>
                      ) : (
                        <Money pence={c.forecast_pence} className="text-fg-muted" />
                      )}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </td>
        </tr>
      )}
    </>
  );
}

function PayslipDialog({ run, empId, grossOnly, onOpenChange, onSaved }: {
  run: Run;
  empId: number;
  grossOnly: boolean;
  onOpenChange: (open: boolean) => void;
  onSaved: () => void;
}) {
  type Payslip = components["schemas"]["PayslipOut"];
  const [rows, setRows] = useState<Payslip[]>([]);
  const [busy, setBusy] = useState(false);
  const [reviewing, setReviewing] = useState<Payslip | null>(null);
  const [actuals, setActuals] = useState<Record<string, string>>({});
  const [facts, setFacts] = useState<Record<string, string>>({});
  useEffect(() => { setFacts({}); }, [reviewing?.id]);
  const basePath = `/api/v1/employments/${empId}/payroll-runs/${run.id}/payslips`;
  const load = () => api.get("/api/v1/employments/{emp_id}/payroll-runs/{run_id}/payslips", {
    path: { emp_id: empId, run_id: run.id },
  }).then((value) => setRows(value as Payslip[]))
    .catch((err: Error) => toast.error(err.message));
  useEffect(() => { load(); }, []);
  const upload = (file: File | undefined) => {
    if (!file) return;
    setBusy(true);
    api.upload(basePath, file).then((value) => {
      const row = value as Payslip;
      setRows((existing) => [...existing.filter((item) => item.id !== row.id), row]);
      onSaved();
    }).catch((err: Error) => toast.error(err.message))
      .finally(() => setBusy(false));
  };
  const saveReview = () => {
    if (!reviewing) return;
    let values: Record<string, number>;
    try {
      values = Object.fromEntries(Object.entries(actuals)
        .filter(([, value]) => value.trim() !== "")
        .map(([key, value]) => [key, poundsToPence(value)]));
    } catch (err) { toast.error((err as Error).message); return; }
    api.patch("/api/v1/employments/{emp_id}/payroll-runs/{run_id}/payslips/{payslip_id}", {
      path: { emp_id: empId, run_id: run.id, payslip_id: reviewing.id },
      body: { components: values, warnings: reviewing.warnings },
    }).then((value) => {
      setRows((existing) => existing.map((row) => row.id === reviewing.id ? value : row));
      setReviewing(value);
      toast.success("Payslip review saved");
    }).catch((err: Error) => toast.error(err.message));
  };
  const confirmReview = () => {
    if (!reviewing) return;
    let printed;
    try { printed = confirmationFacts(facts, grossOnly); } catch (err) { toast.error((err as Error).message); return; }
    let values: Record<string, number>;
    try {
      values = Object.fromEntries(Object.entries(KIND_LABEL).map(([kind, label]) => {
        const value = actuals[kind];
        if (!value?.trim()) throw new Error(`Enter ${label}, including zero`);
        return [kind, poundsToPence(value)];
      }));
    } catch (err) { toast.error((err as Error).message); return; }
    api.post("/api/v1/employments/{emp_id}/payroll-runs/{run_id}/payslips/{payslip_id}/confirm", {
      path: { emp_id: empId, run_id: run.id, payslip_id: reviewing.id },
      body: { actuals: values, ...printed },
    }).then((value) => {
      setRows((existing) => existing.map((row) => row.id === reviewing.id ? value : row));
      setReviewing(value);
      onSaved();
      toast.success("Payslip confirmed");
    }).catch((err: Error) => toast.error(err.message));
  };
  const download = (row: Payslip) => api.download(`${basePath}/${row.id}/download`)
    .then((blob) => {
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = row.original_name;
      link.click();
      URL.revokeObjectURL(link.href);
    }).catch((err: Error) => toast.error(err.message));
  return (
    <Dialog open onOpenChange={onOpenChange}
      title={`Payslips — ${formatDayMonth(run.pay_date)}`}
      description="Upload a private PDF or image. Components remain manual until you review and confirm them.">
      <div className="grid gap-4">
        <Field label="Payslip file" hint="PDF, PNG or JPEG, up to 10 MiB.">{(id) => (
          <Input id={id} type="file" accept=".pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg"
            disabled={busy} onChange={(event) => upload(event.target.files?.[0])} />
        )}</Field>
        {rows.length === 0 ? (
          <p className="text-[12.5px] text-fg-subtle">No payslip uploaded yet.</p>
        ) : <ul className="divide-y divide-border rounded-lg border border-border">
          {rows.map((row) => <li key={row.id} className="flex flex-wrap items-center justify-between gap-3 px-3 py-2 text-[12.5px]">
            <span className="truncate">{row.original_name}</span>
            <span className="flex items-center gap-1">
              <Badge tone={row.status === "confirmed" ? "success" : "warning"}>{row.status}</Badge>
              <Button size="sm" variant="ghost" onClick={() => {
                // Pre-fill from extraction — reviewer verifies, never
                // a silent reconcile (issue #301).
                const extracted = (row.extracted?.components ?? {}) as Record<string, number>;
                setActuals(Object.fromEntries(Object.entries(extracted)
                  .filter(([kind]) => kind in KIND_LABEL)
                  .map(([kind, pence]) => [kind, String(pence / 100)])));
                setReviewing(row);
              }}>Review</Button>
              <Button size="sm" variant="ghost" onClick={() => download(row)}>Download</Button>
            </span>
          </li>)}
        </ul>}
      </div>
      {reviewing && (
        <Dialog open onOpenChange={(open) => { if (!open) setReviewing(null); }}
          title={`Review ${reviewing.original_name}`}
          description="Enter signed totals for every category, including zero for unused categories. Saving review does not reconcile until you confirm.">
          <div className="grid gap-3">
            {!!reviewing.warnings?.length && (
              <ul className="rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-[12px] text-fg">
                {reviewing.warnings.map((w) => <li key={w}>{w}</li>)}
              </ul>
            )}
            {!!reviewing.overtime_findings?.length && (
              <ul className="rounded-lg border border-border px-3 py-2 text-[12px]">
                {reviewing.overtime_findings.map((f, i) => (
                  <li key={i} className="flex justify-between gap-2">
                    <span>{String(f.status)}: {String(f.printed_hours)}h @ {formatPence(Number(f.printed_rate_pence ?? 0))}</span>
                    <Badge tone="warning">{String(f.status)}</Badge>
                  </li>
                ))}
              </ul>
            )}
            {!!reviewing.extracted?.text && (
              <details className="rounded-lg border border-border px-3 py-2 text-[12px]">
                <summary className="cursor-pointer text-fg-muted">Extracted text</summary>
                <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap text-fg-subtle">{String(reviewing.extracted.text)}</pre>
              </details>
            )}
            {Object.keys(KIND_LABEL).map((kind) => (
              <Field key={kind} label={KIND_LABEL[kind] ?? kind}>{(id) => (
                <Input id={id} inputMode="decimal" value={actuals[kind] ?? ""}
                  onChange={(event) => setActuals((current) => ({ ...current, [kind]: event.target.value }))} />
              )}</Field>
            ))}
            <PayrollFactsFields values={facts} onChange={setFacts} grossOnly={grossOnly} />
            <div className="flex justify-end gap-2">
              <Button variant="secondary" onClick={saveReview}>Save review</Button>
              <Button variant="primary" onClick={confirmReview}>Confirm actuals</Button>
            </div>
          </div>
        </Dialog>
      )}
    </Dialog>
  );
}

function ReconcileDialog({ run, empId, grossOnly, onOpenChange, onSaved }: {
  run: Run;
  empId: number;
  grossOnly: boolean;
  onOpenChange: (o: boolean) => void;
  onSaved: () => void;
}) {
  const grouped = new Map<string, {id:number; kind:string; forecast_pence:number}>();
  for (const c of run.components ?? []) {
    const previous = grouped.get(c.kind);
    grouped.set(c.kind, { id:c.id, kind:c.kind, forecast_pence:(previous?.forecast_pence ?? 0)+c.forecast_pence });
  }
  for (const kind of Object.keys(KIND_LABEL)) if (!grouped.has(kind)) grouped.set(kind, {id:0,kind,forecast_pence:0});
  const components = [...grouped.values()];
  const [actuals, setActuals] = useState<Record<string, string>>({});
  const [facts, setFacts] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    let printed;
    const body: Record<string, number> = {};
    try {
      printed = confirmationFacts(facts, grossOnly);
      for (const c of components) {
        const value = actuals[c.kind];
        if (!value?.trim()) throw new Error(`Enter Actual ${KIND_LABEL[c.kind] ?? c.kind}, including zero`);
        body[c.kind] = poundsToPence(value);
      }
    } catch (err) { toast.error((err as Error).message); return; }
    setBusy(true);
    api.post("/api/v1/employments/{emp_id}/payroll-runs/{run_id}/reconcile", {
      path: { emp_id: empId, run_id: run.id },
      body: { actuals: body, ...printed },
    })
      .then(() => { toast.success("Run reconciled against payslip"); onSaved(); onOpenChange(false); })
      .catch((err: Error) => { toast.error(err.message); setBusy(false); });
  };
  return (
    <Dialog open onOpenChange={onOpenChange}
      title={`Reconcile payslip — ${formatDayMonth(run.pay_date)}`}
      description="Enter signed totals for every category, including zero. Negative deductions and positive refunds must match the printed payslip totals."
      footer={<>
        <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
        <Button variant="primary" type="submit" form="ff-reconcile" disabled={busy}>{busy ? "Reconciling…" : "Reconcile"}</Button>
      </>}>
      <form id="ff-reconcile" onSubmit={submit} className="grid gap-3">
        {components.length === 0 && (
          <p className="text-[13px] text-fg-subtle">Enter the complete payslip breakdown before confirming.</p>
        )}
        {components.map((c) => (
          <div key={c.kind} className="grid grid-cols-[1fr_140px] items-center gap-3">
            <span className="text-[13px]">
              {KIND_LABEL[c.kind] ?? c.kind}
              <span className="block text-[11.5px] text-fg-subtle">forecast {formatPence(c.forecast_pence)}</span>
            </span>
            <Input
              sizeVariant="sm"
              inputMode="decimal"
              aria-label={`Actual ${KIND_LABEL[c.kind] ?? c.kind}`}
              placeholder={formatPence(c.forecast_pence)}
              value={actuals[c.kind] ?? ""}
              onChange={(e) => setActuals((s) => ({ ...s, [c.kind]: e.target.value.trim() }))}
            />
          </div>
        ))}
        <PayrollFactsFields values={facts} onChange={setFacts} grossOnly={grossOnly} />
      </form>
    </Dialog>
  );
}

function AddEmploymentDialog({ open, onOpenChange, profiles, employments, onSaved }: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  profiles: Profile[];
  employments: Employment[];
  onSaved: () => void;
}) {
  const [profileId, setProfileId] = useState("");
  const [employer, setEmployer] = useState("");
  const [salaryPolicy, setSalaryPolicy] = useState<SalaryPolicy>("annual_daily");
  const [rounding, setRounding] = useState<RoundingMethod>("per_entry");
  const [hours, setHours] = useState("37.5");
  const [pounds, setPounds] = useState("");
  const [initialShares, setInitialShares] = useState("0");
  const [taxCode, setTaxCode] = useState("");
  const [employmentType, setEmploymentType] = useState<"salaried" | "piecework">("salaried");
  const [sharePaymentMethod, setSharePaymentMethod] = useState<SharePaymentMethod>("payroll_cash");
  const [deductionMode, setDeductionMode] = useState<"paye" | "gross_only">("paye");
  const [effDate, setEffDate] = useState(toISODate(new Date()));
  const [paydayRule, setPaydayRule] = useState("");
  const [paidInto, setPaidInto] = useState("");
  const accounts = useAccounts();
  const [rel, setRel] = useState<"additional" | "replacement" | null>(null);
  const [priorId, setPriorId] = useState("");
  const [endDate, setEndDate] = useState("");
  const [confirmEnd, setConfirmEnd] = useState(false);
  const [busy, setBusy] = useState(false);
  const pid = profileId || String(profiles[0]?.id ?? "");
  const activeEmps = employments.filter(
    (e) => !e.end_date && String(e.profile_id) === pid);
  const prevEmp = activeEmps.find((e) => String(e.id) === priorId)
    ?? (activeEmps.length === 1 ? activeEmps[0] : null);
  const suggestedEnd = (() => {
    const d = new Date(effDate);
    d.setDate(d.getDate() - 1);
    return toISODate(d);
  })();
  const valid = employer.trim() && pid && Number(hours) > 0
    && /^\d+(\.\d{1,4})?$/.test(initialShares)
    && (Number(initialShares) === 0 || Boolean(pounds))
    && (!activeEmps.length || (rel !== null
      && (rel !== "replacement" || (prevEmp !== null
        && Boolean(endDate || suggestedEnd) && confirmEnd))));
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!valid) return;
    setBusy(true);
    api.post("/api/v1/employments", {
      body: {
        profile_id: Number(pid),
        employer: employer.trim(),
        contracted_hours: hours,
        jurisdiction: "england_wales",
        ni_category: "A",
        student_loan_plan: "none",
        salary_policy: salaryPolicy,
        overtime_rounding: rounding,
        pension_mode: "none",
        pension_employee_bps: 0,
        pension_fixed_pence: 0,
        work_days_per_week: "5",
        payday_rule: paydayRule || null,
        paid_into_account_id: paidInto ? Number(paidInto) : null,
        start_date: effDate,
        employment_type: employmentType,
        deduction_mode: deductionMode,
        share_payment_method: sharePaymentMethod,
        initial_salary: pounds || null,
        initial_shares_owned: initialShares,
        initial_salary_effective_date: pounds ? effDate : null,
        initial_tax_code: taxCode || null,
        replaces_employment_id: rel === "replacement" && prevEmp ? prevEmp.id : null,
        replacement_end_date: rel === "replacement" && prevEmp
          ? (endDate || suggestedEnd) : null,
        replacement_confirmed: rel === "replacement" && confirmEnd,
      },
    })
      .then(() => {
        toast.success(`Added ${employer.trim()}`);
        setEmployer("");
        setPounds("");
        setInitialShares("0");
        setTaxCode("");
        onSaved();
        onOpenChange(false);
      })
      .catch((err: Error) => toast.error(err.message))
      .finally(() => setBusy(false));
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Add employment"
      description="A job for a household member — salary is recorded as what it is and when it started."
      footer={<>
        <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
        <Button variant="primary" type="submit" form="ff-add-emp" disabled={!valid || busy}>{busy ? "Adding…" : "Add employment"}</Button>
      </>}>
      <form id="ff-add-emp" onSubmit={submit} className="grid gap-4">
        <Field label="Member">{(id) => (
          <Select id={id} value={pid} onChange={(e) => setProfileId(e.target.value)}>
            {profiles.map((p) => <option key={p.id} value={p.id}>{p.display_name}</option>)}
          </Select>
        )}</Field>
        <Field label="Employer">{(id) => <Input id={id} autoFocus placeholder="e.g. Acme Ltd" value={employer} onChange={(e) => setEmployer(e.target.value)} />}</Field>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Contracted hours / week">{(id) => <Input id={id} inputMode="decimal" value={hours} onChange={(e) => setHours(e.target.value.trim())} />}</Field>
          <Field label="Annual salary (£)" hint="Optional — add it later from the card.">{(id) => (
            <Input id={id} inputMode="decimal" placeholder="e.g. 42000"
              value={pounds} onChange={(e) => setPounds(e.target.value.trim())} />
          )}</Field>
        </div>
        <Field label="Initial shares owned" hint="Recorded with the initial salary from its effective date, up to four decimal places. Enter a salary figure (including zero) to record a holding.">{(id) => (
          <Input id={id} className="min-h-11" inputMode="decimal" value={initialShares}
            onChange={(e) => setInitialShares(e.target.value.trim())} />
        )}</Field>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Employment type">{(id) => (
            <Select id={id} value={employmentType}
              onChange={(ev) => setEmploymentType(ev.target.value as "salaried" | "piecework")}>
              <option value="salaried">Salaried</option>
              <option value="piecework">Piecework</option>
            </Select>
          )}</Field>
          <Field label="Tax deduction mode"
            hint="Gross-only is not tax exempt; record actual tax manually.">{(id) => (
            <Select id={id} value={deductionMode}
              onChange={(ev) => setDeductionMode(ev.target.value as "paye" | "gross_only")}>
              <option value="paye">PAYE</option>
              <option value="gross_only">Gross-only / cash in hand</option>
            </Select>
          )}</Field>
        </div>
        {deductionMode === "paye" && (
          <Field label="Tax code" hint="Optional to save employment; an effective tax code is required for PAYE payday estimates.">{(id) => (
            <Input id={id} placeholder="e.g. 1257L" value={taxCode}
              onChange={(e) => setTaxCode(e.target.value.trim())} />
          )}</Field>
        )}
        <Field label="Employment starts / salary effective from"
          hint="Use the first day this employment applies.">{(id) => (
          <Input id={id} required type="date" value={effDate}
            onChange={(e) => setEffDate(e.target.value)} />
        )}</Field>
        <SharePaymentPicker value={sharePaymentMethod} onChange={setSharePaymentMethod} />
        <CalculationFields salary={salaryPolicy} rounding={rounding}
          onSalary={setSalaryPolicy} onRounding={setRounding} />
        <PaydayPicker value={paydayRule} onChange={setPaydayRule} />
        <Field label="Paid into"
          hint="The account salary lands in — required for paydays to appear in that account's forecast.">{(id) => (
          <Select id={id} value={paidInto}
            onChange={(ev) => setPaidInto(ev.target.value)}>
            <option value="">Not set</option>
            {(accounts.data?.items ?? []).map((a) => (
              <option key={a.id} value={a.id}>{a.name}</option>
            ))}
          </Select>
        )}</Field>
        {activeEmps.length > 0 && (
          <fieldset className="grid gap-2">
            <legend className="text-[13px] font-medium">Employment relationship</legend>
            <p className="text-[12.5px] text-fg-subtle">
              Choose whether this is an additional job or replaces an existing one.
            </p>
            <label className="flex items-start gap-2 text-[13px]">
              <input type="radio" name="ff-emp-rel" className="mt-0.5"
                checked={rel === "additional"}
                onChange={() => setRel("additional")} />
              <span>
                <span className="block font-medium">Additional job</span>
                <span className="block text-[12px] text-fg-subtle">
                  Both salaries run at the same time alongside existing employment.
                </span>
              </span>
            </label>
            <label className="flex items-start gap-2 text-[13px]">
              <input type="radio" name="ff-emp-rel" className="mt-0.5"
                checked={rel === "replacement"}
                onChange={() => { setRel("replacement"); if (!endDate) setEndDate(suggestedEnd); }} />
              <span>
                <span className="block font-medium">Replacement job</span>
                <span className="block text-[12px] text-fg-subtle">
                  Select the prior employer to end before saving.
                </span>
              </span>
            </label>
            {rel === "replacement" && (
              <>
                {activeEmps.length > 1 && (
                  <Field label="Prior employment to replace">{(id) => (
                    <Select id={id} value={priorId} onChange={(e) => {
                      setPriorId(e.target.value);
                      setEndDate("");
                      setConfirmEnd(false);
                    }}>
                      <option value="">Choose an employer</option>
                      {activeEmps.map((emp) => <option key={emp.id} value={emp.id}>{emp.employer}</option>)}
                    </Select>
                  )}</Field>
                )}
                {prevEmp && <Field label={`${prevEmp.employer} last day`}>{(id) => (
                  <Input id={id} type="date" value={endDate}
                    onChange={(e) => setEndDate(e.target.value)} />
                )}</Field>}
                {prevEmp && (
                  <>
                    <p className="rounded-lg border border-warning/25 bg-warning-soft px-3 py-2 text-[12.5px]">
                      Preview: {prevEmp.employer} will end on {formatSmartDate(endDate || suggestedEnd)}.
                    </p>
                    <label className="flex items-start gap-2 text-[12.5px]">
                      <input type="checkbox" className="mt-0.5" checked={confirmEnd}
                        onChange={(e) => setConfirmEnd(e.target.checked)} />
                      Confirm ending {prevEmp.employer} on this date.
                    </label>
                  </>
                )}
              </>
            )}
          </fieldset>
        )}
      </form>
    </Dialog>
  );
}
