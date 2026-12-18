/** Scenarios: the what-if builder (issue #280). A scenario layers ops —
 * add a hypothetical expense/income, remove a scheduled payment, shift
 * one — onto a copy of the movement stream; "run" replays the
 * projection and diffs it against baseline: does the balance dip lower,
 * can you still afford it, does it breach payday? */
import { outstandingMovements } from "../lib/outstandingMovements";
import { useMemo, useState } from "react";
import { toast } from "sonner";
import { undoToast } from "../lib/toast";
import {
  Area, AreaChart, CartesianGrid, Legend, ResponsiveContainer,
  Tooltip, XAxis, YAxis,
} from "recharts";
import { FlaskConical, Play, Plus, Trash2 } from "lucide-react";
import { api } from "../api/client";
import { useApi } from "../api/useApi";
import { useAccounts, useReady } from "../api/hooks";
import type { components } from "../api/schema";
import { DataView } from "../components/DataView";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { Dialog } from "../components/Dialog";
import { Field, Input, Select } from "../components/Field";
import { PageHeader, Stat } from "../components/Display";
import { Skeleton } from "../components/Feedback";
import { Money } from "../components/Money";
import { Panel } from "../components/Panel";
import { cn } from "../lib/cn";
import {
  formatDayMonth, formatPence, formatPenceCompact, formatWeekdayDayMonth,
  toISODate,
} from "../lib/format";

type Scenario = components["schemas"]["ScenarioOut"];
type Op = components["schemas"]["ScenarioOpOut"];
type Run = components["schemas"]["ScenarioRunOut"];
type Movement = components["schemas"]["ExpectedMovementOut"];
type OpKind = "add" | "remove" | "shift";

const KIND_LABEL: Record<string, string> = {
  add: "Add", remove: "Remove", shift: "Shift",
};

function minimumDay(day: string | null) {
  return day ? formatDayMonth(day) : "Opening balance";
}

export function Scenarios() {
  const ready = useReady();
  const [rev, setRev] = useState(0);
  const [selected, setSelected] = useState<number | null>(null);
  const scenarios = useApi(() => api.get("/api/v1/scenarios"), ready, [rev]);
  const accounts = useAccounts(rev);
  const [addingScenario, setAddingScenario] = useState(false);
  const [editing, setEditing] = useState<Op>();
  const [addingOp, setAddingOp] = useState<OpKind | null>(null);
  const refresh = () => setRev((r) => r + 1);

  const current = scenarios.data?.find((s) => s.id === selected)
    ?? scenarios.data?.[0];
  const ops = useApi(
    () => current
      ? api.get("/api/v1/scenarios/{scenario_id}/ops",
          { path: { scenario_id: current.id } })
      : Promise.resolve([]),
    ready && current != null, [current?.id, rev]);

  const movements = useApi(() => {
    const today = new Date();
    const end = new Date(today);
    end.setDate(end.getDate() + 365);
    return api.get("/api/v1/expected-movements", {
      query: { start: toISODate(today), end: toISODate(end) },
    }).then(outstandingMovements);
  }, ready && current != null, [current?.id, rev]);

  const [accountId, setAccountId] = useState("");
  const [days, setDays] = useState("90");
  const [result, setRun] = useState<{ run: Run; revision: number } | null>(null);
  const [running, setRunning] = useState(false);
  const accountItems = accounts.data?.items ?? [];
  const effectiveAccount = accountId
    || (accountItems[0] ? String(accountItems[0].id) : "");

  const run = result && result.revision === rev && result.run.scenario_id === current?.id
    && result.run.account_id === Number(effectiveAccount) && result.run.days === Number(days)
    ? result.run : null;

  const acctName = (id: number | null) =>
    accountItems.find((a) => a.id === id)?.name ?? "";

  const overlay = useMemo(() => {
    if (!run) return [];
    const base = new Map(run.baseline.days.map((d) => [d.date, d.balance_pence]));
    return run.projection.days.map((d) => ({
      date: d.date,
      baseline: base.get(d.date) ?? null,
      scenario: d.balance_pence,
    }));
  }, [run]);

  const doRun = () => {
    if (!current || !effectiveAccount) return;
    setRunning(true);
    api.get("/api/v1/scenarios/{scenario_id}/run", {
      path: { scenario_id: current.id },
      query: { account_id: Number(effectiveAccount), days: Number(days) || 90 },
    }).then((response) => setRun({ run: response, revision: rev }))
      .catch((e: Error) => toast.error(e.message))
      .finally(() => setRunning(false));
  };

  const createScenario = (name: string) =>
    api.post("/api/v1/scenarios", { body: { name } })
      .then((s) => { setSelected(s.id); setAddingScenario(false); refresh(); })
      .catch((e: Error) => toast.error(e.message));

  const deleteScenario = (s: Scenario) => {
    // Capture the op layer before deleting so Undo can rebuild it.
    const savedOps = s.id === current?.id ? (ops.data ?? []) : [];
    const opBody = (o: Op) => ({
      kind: o.kind,
      expected_movement_id: o.expected_movement_id,
      account_id: o.account_id,
      expected_date: o.expected_date,
      amount: o.amount_pence,
      label: o.label, options: o.options,
    });
    return api.delete("/api/v1/scenarios/{scenario_id}", { path: { scenario_id: s.id } })
      .then(() => {
        setSelected(null); setRun(null); refresh();
        undoToast(`${s.name} deleted`, async () => {
          const created = await api.post("/api/v1/scenarios",
            { body: { name: s.name } });
          for (const o of savedOps) {
            await api.post("/api/v1/scenarios/{scenario_id}/ops", {
              path: { scenario_id: created.id }, body: opBody(o) });
          }
          refresh();
        });
      })
      .catch((e: Error) => toast.error(e.message));
  };

  const deleteOp = (op: Op) =>
    api.delete("/api/v1/scenarios/{scenario_id}/ops/{op_id}", {
      path: { scenario_id: current!.id, op_id: op.id },
    }).then(() => {
      refresh(); setRun(null);
      undoToast("Change removed", () =>
        api.post("/api/v1/scenarios/{scenario_id}/ops", {
          path: { scenario_id: current!.id },
          body: {
            kind: op.kind,
            expected_movement_id: op.expected_movement_id,
            account_id: op.account_id,
            expected_date: op.expected_date,
            amount: op.amount_pence,
            label: op.label, options: op.options,
          },
        }).then(refresh));
    }).catch((e: Error) => toast.error(e.message));

  const movementLabel = (op: Op) => {
    const m = (Array.isArray(movements.data) ? movements.data : [])
      .find((x) => x.id === op.expected_movement_id);
    return m?.label ?? (op.expected_movement_id != null ? `movement #${op.expected_movement_id}` : "");
  };

  return (
    <div>
      <PageHeader
        title="Scenarios"
        description="What-if sandbox — add, remove or shift payments and see the difference before you commit."
        actions={
          <Button variant="primary" size="sm" onClick={() => setAddingScenario(true)}>
            <Plus /> New scenario
          </Button>
        }
      />

      <DataView
        state={{ ...scenarios, data: scenarios.data ?? null }}
        empty="No scenarios yet"
        emptyIcon={FlaskConical}
        emptyDescription={'Try "Cancel the gym for 3 months" or "What if the boiler needs £400?" — build the change, run it, see the balance curve.'}
        emptyAction={<Button variant="primary" onClick={() => setAddingScenario(true)}><Plus /> New scenario</Button>}
        loading={<Skeleton className="h-64 w-full rounded-xl" />}
      >
        {(list) => (
          <div className="grid gap-4 lg:grid-cols-[minmax(0,260px)_1fr]">
            {/* Scenario picker */}
            <Panel title="Scenarios" flush>
              <ul className="divide-y divide-border">
                {list.map((s) => (
                  <li key={s.id}>
                    <button
                      type="button"
                      onClick={() => { setSelected(s.id); setRun(null); }}
                      className={cn("flex w-full items-center justify-between gap-2 px-4 py-2.5 text-left text-[13.5px] transition-colors hover:bg-surface-2/60",
                        current?.id === s.id && "bg-accent-soft/50 font-medium")}
                      aria-current={current?.id === s.id}
                    >
                      <span className="truncate">{s.name}</span>
                      <Trash2
                        role="button"
                        aria-label={`Delete ${s.name}`}
                        className="size-3.5 shrink-0 text-fg-subtle hover:text-negative"
                        onClick={(e) => { e.stopPropagation(); void deleteScenario(s); }}
                      />
                    </button>
                  </li>
                ))}
              </ul>
            </Panel>

            {current && (
              <div className="space-y-4">
                {/* Ops layer */}
                <Panel
                  title={`Changes — ${current.name}`}
                  description="Each change applies on top of the real schedule — the ledger itself is never touched."
                  flush
                  actions={
                    <div className="flex gap-1.5">
                      {(["add", "remove", "shift"] as const).map((k) => (
                        <Button key={k} variant="secondary" size="sm"
                          onClick={() => setAddingOp(k)}
                          aria-label={`${KIND_LABEL[k]} a change`}>
                          {KIND_LABEL[k]}
                        </Button>
                      ))}
                    </div>
                  }
                >
                  {(ops.data ?? []).length === 0 ? (
                    <p className="px-4 py-6 text-center text-[13px] text-fg-subtle">
                      No changes yet — add one above.
                    </p>
                  ) : (
                    <ul className="divide-y divide-border">
                      {(ops.data ?? []).map((o) => (
                        <li key={o.id} className="flex items-center gap-3 px-4 py-2.5">
                          <Badge tone={o.kind === "add" ? "success" : o.kind === "remove" ? "error" : "info"}>
                            {KIND_LABEL[o.kind] ?? o.kind}
                          </Badge>
                          <div className="min-w-0 flex-1">
                            <p className="truncate text-[13.5px]">
                              {o.kind === "add"
                                ? <>{o.label ?? "Custom"}{o.options && ` · ${o.options.type}`} · {acctName(o.account_id)} · {formatDayMonth(o.expected_date ?? "")}</>
                                : <>{movementLabel(o)}{o.kind === "shift" && o.expected_date ? ` → ${formatDayMonth(o.expected_date)}` : ""}</>}
                            </p>
                          </div>
                          {o.kind === "add" && <Button variant="ghost" size="sm"
                            aria-label={`Edit change ${o.label}`} onClick={() => { setEditing(o); setAddingOp("add"); }}>
                            Edit
                          </Button>}
                          {o.amount_pence != null && (
                            <Money pence={o.amount_pence} signed tone="auto" className="font-medium" />
                          )}
                          <Button variant="ghost" size="icon-sm"
                            aria-label={`Remove change ${o.label ?? o.id}`}
                            onClick={() => deleteOp(o)}>
                            <Trash2 />
                          </Button>
                        </li>
                      ))}
                    </ul>
                  )}
                </Panel>

                {/* Run controls + result */}
                <Panel
                  title="Run the what-if"
                  description="Replays the balance projection with your changes applied."
                >
                  <div className="flex flex-wrap items-end gap-3">
                    <Field label="Account" className="min-w-44 flex-1">{(_id) => (
                      <Select aria-label="Scenario account" value={effectiveAccount}
                        onChange={(e) => { setAccountId(e.target.value); setRun(null); }}>
                        {accountItems.map((a) => (
                          <option key={a.id} value={a.id}>{a.name}</option>
                        ))}
                      </Select>
                    )}</Field>
                    <Field label="Horizon">{(_id) => (
                      <Select aria-label="Horizon" value={days} onChange={(e) => { setDays(e.target.value); setRun(null); }}>
                        <option value="30">30 days</option>
                        <option value="90">90 days</option>
                        <option value="180">180 days</option>
                        <option value="365">1 year</option>
                      </Select>
                    )}</Field>
                    <Button variant="primary" onClick={doRun} disabled={running || !effectiveAccount}>
                      <Play /> {running ? "Running…" : "Run"}
                    </Button>
                  </div>

                  {run && (
                    <div className="mt-4 space-y-4">
                      <div className="grid grid-cols-2 gap-3 lg:grid-cols-3">
                        <Stat label="Lowest point change"
                          value={<Money pence={run.diff.min_balance_delta_pence} signed tone="auto" />}
                          hint={run.diff.min_balance_changed
                            ? `${minimumDay(run.diff.baseline_min_balance_date)} → ${minimumDay(run.diff.scenario_min_balance_date)}`
                            : "No change"}
                          className="rounded-lg border border-border bg-surface-2/60 p-3" />
                        <Stat label="Safe to spend change"
                          value={<Money pence={run.diff.safe_to_spend_delta_pence} signed tone="auto" />}
                          className="rounded-lg border border-border bg-surface-2/60 p-3" />
                        <Stat label="Scenario lowest"
                          value={<Money pence={run.diff.scenario_min_balance_pence} />}
                          hint={`was ${formatPence(run.diff.baseline_min_balance_pence)}`}
                          className="hidden rounded-lg border border-border bg-surface-2/60 p-3 lg:block" />
                      </div>
                      <p className="text-sm">
                        Closing balance change · {formatPence((overlay.at(-1)?.scenario ?? 0) - (overlay.at(-1)?.baseline ?? 0))}
                      </p>
                      <p className="text-sm">{fundingStatus(run.projection)}</p>
                      <ScenarioChart data={overlay} />
                      {run.diff.paydays.length > 0 && (
                        <div>
                          <p className="mb-1.5 text-[12.5px] font-medium text-fg-muted">Balance on paydays</p>
                          <ul className="divide-y divide-border rounded-lg border border-border">
                            {run.diff.paydays.map((p) => (
                              <li key={p.date} className="flex items-center justify-between px-3 py-2 text-[13px]">
                                <span>{formatWeekdayDayMonth(p.date)}</span>
                                <span className="tnum">
                                  <Money pence={p.baseline_balance_pence} />
                                  <span className="mx-1.5 text-fg-subtle">→</span>
                                  <Money pence={p.scenario_balance_pence} />
                                  <Money pence={p.delta_pence} signed tone="auto" className="ml-2" />
                                </span>
                              </li>
                            ))}
                          </ul>
                        </div>
                      )}
                    </div>
                  )}
                </Panel>
              </div>
            )}
          </div>
        )}
      </DataView>

      {addingScenario && (
        <ScenarioDialog onClose={() => setAddingScenario(false)} onSave={createScenario} />
      )}
      {addingOp === "add" && current && (
        <ChangeDialog scenarioId={current.id} accounts={accountItems} defaultAccount={effectiveAccount} existing={editing} days={Number(days)}
          onClose={() => { setAddingOp(null); setEditing(undefined); }}
          onSaved={() => { setAddingOp(null); setEditing(undefined); setRun(null); refresh(); }} />
      )}
      {addingOp && addingOp !== "add" && current && (
        <OpDialog
          kind={addingOp}
          scenarioId={current.id}
          movements={Array.isArray(movements.data) ? movements.data : []}
          onClose={() => setAddingOp(null)}
          onSaved={() => { setAddingOp(null); setRun(null); refresh(); }}
        />
      )}
    </div>
  );
}

/** Baseline vs scenario overlay — same balance-curve language as the
 * Forecast chart, second series dashed. */
function ScenarioChart({ data }: {
  data: { date: string; baseline: number | null; scenario: number }[];
}) {
  if (data.length < 2) return null;
  return (
    <div role="img" aria-label="Scenario projection compared with baseline"
      className="h-56 w-full">
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
          <CartesianGrid vertical={false} stroke="var(--chart-grid)" strokeDasharray="3 4" />
          <XAxis dataKey="date" tickFormatter={formatDayMonth} tickLine={false}
            axisLine={false} minTickGap={48}
            tick={{ fill: "var(--fg-subtle)", fontSize: 11.5 }} dy={6} />
          <YAxis tickFormatter={formatPenceCompact} tickLine={false} axisLine={false}
            width={56} tick={{ fill: "var(--fg-subtle)", fontSize: 11.5 }} />
          <Tooltip
            formatter={(v) => formatPence(Number(v))}
            labelFormatter={(l) => formatWeekdayDayMonth(String(l))}
            contentStyle={{
              background: "var(--surface)", border: "1px solid var(--border)",
              borderRadius: 10, fontSize: 12.5,
            }}
          />
          <Legend wrapperStyle={{ fontSize: 12.5 }} />
          <Area type="monotone" dataKey="baseline" name="Baseline"
            stroke="var(--fg-subtle)" strokeWidth={1.5} strokeDasharray="5 4"
            fill="none" isAnimationActive={false} />
          <Area type="monotone" dataKey="scenario" name="Scenario"
            stroke="var(--chart-line)" strokeWidth={2} fill="var(--chart-line)"
            fillOpacity={0.12} isAnimationActive={false} />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}

function ScenarioDialog({ onClose, onSave }: {
  onClose: () => void;
  onSave: (name: string) => void;
}) {
  const [name, setName] = useState("");
  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose(); }}
      title="New scenario"
      description='A name for the what-if — "No gym for 3 months", "Car insurance hikes £20/mo".'
      footer={<>
        <Button variant="ghost" onClick={onClose}>Cancel</Button>
        <Button variant="primary" type="submit" form="ff-scenario" disabled={!name.trim()}>
          Create
        </Button>
      </>}>
      <form id="ff-scenario" onSubmit={(e) => { e.preventDefault(); if (name.trim()) onSave(name.trim()); }}>
        <Field label="Name">{(_id) => (
          <Input aria-label="Scenario name" required autoFocus
            value={name} onChange={(e) => setName(e.target.value)} />
        )}</Field>
      </form>
    </Dialog>
  );
}

function OpDialog({ kind, scenarioId, movements, onClose, onSaved }: {
  kind: "shift" | "remove";
  scenarioId: number;
  movements: Movement[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const [date, setDate] = useState(toISODate(new Date()));
  const [movementId, setMovementId] = useState("");
  const [busy, setBusy] = useState(false);

  const picked = movements.find((m) => String(m.id) === movementId);
  const canSubmit = movementId && (kind === "shift" ? date : true);

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSubmit) return;
    setBusy(true);
    api.post("/api/v1/scenarios/{scenario_id}/ops", {
      path: { scenario_id: scenarioId },
      body: {
        kind,
        expected_movement_id: Number(movementId),
        ...(kind === "shift" ? { expected_date: date } : {}),
      },
    }).then(() => { toast.success("Change added"); onSaved(); })
      .catch((err: Error) => { toast.error(err.message); setBusy(false); });
  };

  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose(); }}
      title={`${KIND_LABEL[kind]} a change`}
      description={kind === "remove"
          ? "Suppress a scheduled payment — the real one stays, the projection skips it."
          : "Move a scheduled payment to a different date."}
      footer={<>
        <Button variant="ghost" onClick={onClose}>Cancel</Button>
        <Button variant="primary" type="submit" form="ff-op" disabled={busy || !canSubmit}>
          {busy ? "Adding…" : "Add change"}
        </Button>
      </>}>
      <form id="ff-op" onSubmit={submit} className="grid gap-4">
            <Field label="Scheduled payment">{(_id) => (
              <Select aria-label="Movement" required value={movementId}
                onChange={(e) => setMovementId(e.target.value)}>
                <option value="" disabled>Choose…</option>
                {movements.map((m) => (
                  <option key={m.id} value={m.id}>
                    {formatDayMonth(m.expected_date)} — {m.label} — {formatPence(m.amount_pence)}
                  </option>
                ))}
              </Select>
            )}</Field>
            {kind === "shift" && (
              <Field label="Move to">{(_id) => (
                <Input aria-label="New date" required type="date"
                  value={date} onChange={(e) => setDate(e.target.value)} />
              )}</Field>
            )}
            {kind === "remove" && picked && (
              <p className="text-[12.5px] text-fg-subtle">
                Suppresses <Money pence={picked.amount_pence} signed /> expected on {formatDayMonth(picked.expected_date)} — the real schedule is untouched.
              </p>
            )}
      </form>
    </Dialog>
  );
}

function fundingStatus(projection: Run["projection"]) {
  const floor = Math.max(0, projection.threshold_pence ?? 0);
  if (projection.start_balance_pence < floor) return "Opening balance below the required minimum.";
  const shortfall = projection.days.find(d => d.balance_pence < floor);
  return shortfall ? "First projected shortfall · " + formatWeekdayDayMonth(shortfall.date)
    : "Scheduled bills covered at the end of each day in this forecast.";
}
function ChangeDialog({ scenarioId, accounts, defaultAccount, days, existing, onClose, onSaved }: {
  defaultAccount: string;
  scenarioId: number;
  accounts: components["schemas"]["AccountOut"][];
  days: number;
  existing?: Op;
  onClose: () => void;
  onSaved: () => void;
}) {
  const prior = existing?.options;
  const [type, setType] = useState<string>(prior?.type ?? "once");
  const [label, setLabel] = useState(existing?.label ?? "");
  const [selected, setAccount] = useState(String(existing?.account_id ?? ""));
  const account = selected || defaultAccount;
  const cashAccount = accounts.find(a => String(a.id) === account)?.id;
  const tomorrow = new Date();
  tomorrow.setDate(tomorrow.getDate() + 1);
  const [first, setFirst] = useState(existing?.expected_date ?? toISODate(tomorrow));
  const [end, setEnd] = useState(prior?.until ? "date" : prior?.type === "repeat" && prior.count ? "count" : "horizon");
  const [until, setUntil] = useState(prior?.until ?? "");
  const [count, setCount] = useState(String(prior?.type === "repeat" ? prior.count ?? 12 : 12));
  const [cadence, setCadence] = useState(prior?.type === "repeat" ? "custom" : "months-1");
  const [unit, setUnit] = useState(prior?.type === "repeat" ? prior.unit : "months");
  const [step, setStep] = useState(String(prior?.type === "repeat" ? prior.interval : 1));
  const [last, setLast] = useState(prior?.type === "repeat" && !!prior.month_end);
  const [expense, setExpense] = useState((existing?.amount_pence ?? 0) < 0);
  const [mode, setMode] = useState<components["schemas"]["Salary"]["mode"]>(
    prior?.type === "salary" ? prior.mode : "percent");
  const [empId, setEmpId] = useState(prior?.type === "salary" ? String(prior.employer_id) : "");
  const [ruleId, setRuleId] = useState(prior?.type === "funding" ? String(prior.rule_id) : "");
  const initial = prior?.type === "salary" ? prior.value : prior?.type === "funding"
    ? prior.pence : existing?.amount_pence;
  const [amount, setAmount] = useState(initial == null ? "" : String((prior?.type === "repeat" ? Math.abs(initial) : initial) / 100));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<components["schemas"]["Preview"] | null>(null);
  const jobs = useApi(() => api.get("/api/v1/employments", { query: { size: 200 } }), type === "salary", [type]);
  const rules = useApi(() => api.get("/api/v1/transfer-rules"), type === "funding", [type]);
  const accountName = (id: number | null) => accounts.find(a => a.id === id)?.name;
  const eligible = jobs.data?.items.filter(j => j.employment_type !== "piecework" && j.payday_rule && accountName(j.paid_into_account_id)) ?? [];
  const transfers = rules.data?.items.filter(r => r.active && accountName(r.source_account_id) && accountName(r.dest_account_id)) ?? [];
  const job = eligible.find(j => String(j.id) === empId);
  const rule = transfers.find(r => String(r.id) === ruleId);
  const aid = type === "salary" ? job?.paid_into_account_id : type === "funding" ? rule?.source_account_id : cashAccount;
  const weeks = cadence === "custom" ? unit === "weeks" : cadence.startsWith("weeks");
  const interval = Number(cadence === "custom" ? step : cadence.split("-")[1]);
  const pence = Math.round(Number(amount) * 100);
  const stop = end === "date" ? until : null;
  const body: components["schemas"]["ScenarioOpIn"] = {
    kind: "add", account_id: aid, label: label.trim(), expected_date: first,
    ...(type === "once" ? { amount: pence } : type === "repeat" ? {
      amount: expense ? -pence : pence,
      options: { type, unit: weeks ? "weeks" : "months", interval, month_end: !weeks && last,
        count: end === "count" ? Number(count) : null, until: stop },
    } : type === "salary" ? {
      options: { type, employer_id: Number(empId), mode, value: pence, until: stop },
    } : { options: { type: "funding", rule_id: Number(ruleId), pence, until: stop } }),
  };
  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy || !aid) return;
    setBusy(true);
    setError("");
    try {
      if (type !== "once" && !preview) {
        setPreview(await api.post("/api/v1/scenarios/{scenario_id}/preview", {
          path: { scenario_id: scenarioId }, query: { days }, body,
        }));
        return;
      }
      if (existing) {
        await api.put("/api/v1/scenarios/{scenario_id}/ops/{op_id}", {
          path: { scenario_id: scenarioId, op_id: existing.id }, body,
        });
      } else {
        await api.post("/api/v1/scenarios/{scenario_id}/ops", { path: { scenario_id: scenarioId }, body });
      }
      onSaved();
    } catch (err) {
      setError((err as Error).message);
    } finally { setBusy(false); }
  };
  return <Dialog open onOpenChange={open => { if (!open) onClose(); }}
    title={existing ? "Edit change" : "Add a change"}
    description="Compare a hypothetical change without changing your real accounts."
    footer={<>
      <Button variant="ghost" onClick={onClose}>Cancel</Button>
      <Button variant="primary" type="submit" form="ff-change" disabled={busy || !aid || !label.trim() || !amount || !first}>
        {busy ? "Checking…" : type !== "once" && !preview ? "Preview" : existing ? "Save change" : "Add change"}
      </Button>
    </>}>
    <form id="ff-change" onSubmit={submit} onChange={() => { setPreview(null); setError(""); }}>
      <fieldset disabled={busy} className="grid gap-4 sm:grid-cols-2">
        <Field label="Change type" className="sm:col-span-2">{id => (
          <Select id={id} aria-label="Change type" value={type} onChange={e => {
            setType(e.target.value); setAmount(""); setEnd("horizon");
          }}>
            <option value="once">One-off income or expense</option>
            <option value="repeat">Recurring income or expense</option>
            <option value="salary">Employer salary change</option>
            <option value="funding">Contribution or bills-space top-up</option>
          </Select>
        )}</Field>
        <Field label="Label">{id => <Input id={id} aria-label="Op label" required maxLength={200}
          value={label} onChange={e => setLabel(e.target.value)} />}</Field>
        <Field label={type === "once" ? "On" : type === "repeat" ? "First payment" : "Effective from"}>{id =>
          <Input id={id} aria-label="Op date" type="date" required value={first} onChange={e => setFirst(e.target.value)} />}</Field>
        {type === "salary" ? <>
          <Field label="Employer" className="sm:col-span-2" hint={eligible.length ? "Applies on scheduled pay dates, including early pay." : "Configure a salary, payday and receiving account in Salary first."}>{id =>
            <Select id={id} required value={empId} onChange={e => setEmpId(e.target.value)}>
              <option value="">Select employer…</option>
              {eligible.map(j => <option key={j.id} value={j.id}>{j.employer} → {accountName(j.paid_into_account_id)}</option>)}
            </Select>}</Field>
          <Field label="Change to annual pay">{id =>
            <Select id={id} value={mode} onChange={e => { setMode(e.target.value as typeof mode); setAmount(""); }}>
              <option value="percent">Increase or decrease (%)</option>
              <option value="delta">Increase or decrease (£)</option>
              <option value="replace">New gross salary (£)</option>
            </Select>}</Field>
        </> : type === "funding" ?
          <Field label="Agreed schedule" className="sm:col-span-2" hint="Set each contributor’s amount separately. Both sides of each unpaid transfer change together.">{id =>
            <Select id={id} required value={ruleId} onChange={e => setRuleId(e.target.value)}>
              <option value="">Select transfer…</option>
              {transfers.map(r => <option key={r.id} value={r.id}>{r.name} · {accountName(r.source_account_id)} → {accountName(r.dest_account_id)}</option>)}
            </Select>}</Field>
          : <Field label="Account">{id =>
            <Select id={id} aria-label="Op account" required value={cashAccount ?? ""} onChange={e => setAccount(e.target.value)}>
              {!cashAccount && <option value="">Choose an account</option>}
              {accounts.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
            </Select>}</Field>}
        <Field label={type === "salary" && mode === "percent" ? "Change (%)" : type === "funding" ? "New amount (£)" : "Amount (£)"}
          hint={type === "salary" && mode !== "replace" ? "Enter a negative value for a pay cut." : type === "once" ? "Negative spends, positive adds." : undefined}>{id =>
          <Input id={id} aria-label="Op amount" type="number" required step="0.01"
            min={type === "repeat" ? 0.01 : type === "funding" || (type === "salary" && mode === "replace") ? 0 : undefined}
            value={amount} onChange={e => setAmount(e.target.value)} />}</Field>
        {type === "repeat" && <>
          <Field label="Direction">{id => <Select id={id} value={expense ? "expense" : "income"} onChange={e => setExpense(e.target.value === "expense")}>
            <option value="income">Income</option><option value="expense">Expense</option>
          </Select>}</Field>
          <Field label="Frequency">{id => <Select id={id} value={cadence} onChange={e => setCadence(e.target.value)}>
            <option value="weeks-1">Weekly</option><option value="weeks-2">Fortnightly</option>
            <option value="weeks-4">Every four weeks</option><option value="months-1">Monthly</option>
            <option value="months-3">Quarterly</option><option value="months-12">Yearly</option>
            <option value="custom">Custom</option>
          </Select>}</Field>
          {cadence === "custom" && <>
            <Field label="Every">{id => <Input id={id} required type="number" min={1} max={520} value={step} onChange={e => setStep(e.target.value)} />}</Field>
            <Field label="Unit">{id => <Select id={id} value={unit} onChange={e => setUnit(e.target.value === "weeks" ? "weeks" : "months")}>
              <option value="weeks">Weeks</option><option value="months">Months</option>
            </Select>}</Field>
          </>}
          {!weeks && <label className="text-sm sm:col-span-2"><input type="checkbox" checked={last} onChange={e => setLast(e.target.checked)} /> Use the last day of the month</label>}
        </>}
        {type !== "once" && <>
          <Field label="Ends">{id => <Select id={id} value={end} onChange={e => setEnd(e.target.value)}>
            <option value="horizon">Ongoing</option><option value="date">On a date</option>
            {type === "repeat" && <option value="count">After a number of payments</option>}
          </Select>}</Field>
          {end === "count" && <Field label="Payments">{id => <Input id={id} required type="number" min={1} max={10000} value={count} onChange={e => setCount(e.target.value)} />}</Field>}
          {end === "date" && <Field label="Until (inclusive)">{id => <Input id={id} required type="date" min={first} value={until} onChange={e => setUntil(e.target.value)} />}</Field>}
        </>}
      </fieldset>
      {preview && <div role="status" className="mt-4 space-y-1 rounded-lg bg-surface-2 p-3 text-sm">
        <strong>{preview.count} payments in {days} days · {formatPence(preview.total_pence)} change</strong>
        <p>{preview.dates.map(formatDayMonth).join(" · ")}{preview.count > 4 ? " …" : ""}</p>
        {preview.first_before != null && preview.first_after != null &&
          <p>First {type === "salary" ? "net pay" : "transfer"} · {formatPence(preview.first_before)} → {formatPence(preview.first_after)}</p>}
        {!preview.count && <p>No dates within this forecast. Check the start date or horizon.</p>}
      </div>}
      {error && <p role="alert" className="mt-3 text-sm text-negative">{error}</p>}
    </form>
  </Dialog>;
}
