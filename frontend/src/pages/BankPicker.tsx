import { useState } from "react";
import { Link } from "react-router-dom";
import { ArrowUpRight, ChevronRight, FileUp, Search, Settings2, ShieldCheck } from "lucide-react";
import { api } from "../api/client";
import { useApi } from "../api/useApi";
import type { components } from "../api/schema";
import { Button } from "../components/Button";
import { Dialog } from "../components/Dialog";
import { Field, Input } from "../components/Field";

type Bank = components["schemas"]["Institution"];
type Connection = components["schemas"]["BankConnectionOut"];
type Product = "accounts" | "cards";

const normalise = (s: string) => s.toLowerCase().replace(/[^a-z0-9]/g, "");
const aliases: Record<string, string> = {
  "ob-amex": "Amex", "ob-ms": "Marks and Spencer", "ob-bos": "BoS",
  "ob-rbs": "RBS", "ob-transferwise": "TransferWise",
};

function initials(bank: Bank) {
  const brand = bank.name.replace(/ (Business|Bankline|Personal|\(formerly.*\))$/, "");
  if (/^[A-Z&]{2,4}$/.test(brand)) return brand;
  return brand.split(" ").map(word => word[0]).join("").slice(0, 3).toUpperCase();
}

function products(bank: Bank) {
  if (bank.products.length > 1) return "Accounts & cards";
  return bank.products.includes("cards") ? "Credit cards" : "Bank accounts";
}

export function BankPicker({ renewal, onClose, onDirect, onConnected }: {
  renewal: Connection | null;
  onClose: () => void;
  onDirect: (provider: string) => void;
  onConnected: (connection: Connection) => void;
}) {
  const directory = useApi(() => api.get("/api/v1/banking/uk/banks"), true, []);
  const [saved, setSaved] = useState<typeof directory.data>(null);
  const data = saved ?? directory.data;
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(renewal?.bank_route?.split("/")[0] ?? "");
  const [settings, setSettings] = useState(false);
  const [client, setClient] = useState("");
  const [secret, setSecret] = useState("");
  const [url, setUrl] = useState("");
  const [redirect, setRedirect] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const banks = data?.institutions ?? [];
  const bank = banks.find(b => b.id === selected);
  const matches = banks.filter(b => [b.name, b.id.slice(3), aliases[b.id] ?? ""]
    .some(s => normalise(s).includes(normalise(query))));
  if (!banks.some(b => b.id === "ob-starling") && "starling".includes(normalise(query))) {
    matches.push({ id: "ob-starling", name: "Starling", products: [] });
    matches.sort((a, b) => a.name.localeCompare(b.name));
  }
  const setup = settings || (!!selected && data && !data.configured && selected !== "ob-starling");
  function back() {
    if (renewal && !settings && !url) return onClose();
    if (!settings && !url) setSelected("");
    setError(""); setUrl(""); setRedirect(""); setSecret(""); setClient(""); setSettings(false);
  }
  async function run(fn: () => Promise<void>) {
    if (busy) return;
    setError(""); setBusy(true);
    try { await fn(); }
    catch (e) { setError(e instanceof Error ? e.message : "Bank access failed. Try again."); }
    finally { setBusy(false); }
  }
  function start(product: Product) {
    void run(async () => {
      const result = await api.post("/api/v1/banking/uk/start", {
        body: { bank: selected, product, connection_id: renewal?.id ?? null },
      });
      setUrl(result.url);
    });
  }
  const title = setup ? "Set up UK Open Banking" : selected
    ? (renewal ? "Renew " : "Connect ") + (bank?.name ?? renewal?.label ?? "bank") : "Choose your bank";
  return <Dialog open onOpenChange={o => { if (!o && !busy) onClose(); }}
    title={title} description={setup ? "One-time household setup by an administrator."
      : selected ? "Read-only access to balances and transactions."
      : "Find a UK bank, building society or credit card provider."}
    footer={<div className="flex flex-wrap items-center justify-between gap-2 w-full">
      {selected || settings ? <Button variant="ghost" disabled={busy} onClick={back}>
        {renewal && !settings && !url ? "Cancel" : "Back"}
      </Button> : <Button variant="ghost" size="sm" onClick={() => setSettings(true)}>
        <Settings2 /> Open Banking setup
      </Button>}
      <Link className="inline-flex items-center gap-2 text-[13px] font-medium hover:underline"
        to="/transactions?import=statement"><FileUp className="size-4" /> Import a statement</Link>
    </div>}>
    <div className="grid gap-3 text-[13px]">
      {error && <p role="alert" className="text-negative">{error}</p>}
      {setup ? <form className="grid gap-4" onSubmit={e => {
        e.preventDefault();
        void run(async () => {
          try {
            const result = await api.post("/api/v1/banking/uk/setup", {
              body: { client_id: client.trim(), client_secret: secret.trim() },
            });
            setSaved(result); setSettings(false); setClient("");
            if (!selected) setQuery("");
          } finally { setSecret(""); }
        });
      }}>
        <p>{bank ? bank.name + " uses" : "These banks use"} TrueLayer. You need a dedicated
          Data API app with UK access. Availability and charges depend on your provider agreement.</p>
        <ol className="list-decimal pl-5 space-y-2 text-fg-muted">
          <li>Open <a href="https://console.truelayer.com/" target="_blank" rel="noreferrer"
            className="underline text-fg">TrueLayer Console</a> and choose your read-only app.</li>
          <li>Register the return address <code className="select-all break-all text-fg">
            https://console.truelayer.com/redirect-page</code>.</li>
          <li>Enter the app details below. Never enter a bank password or PIN here.</li>
        </ol>
        <Field label="Client ID">{id => <Input id={id} required autoComplete="off"
          value={client} onChange={e => setClient(e.target.value)} />}</Field>
        <Field label="Client secret">{id => <Input id={id} required type="password" autoComplete="off"
          value={secret} onChange={e => setSecret(e.target.value)} />}</Field>
        {data?.configured && <p>Replacing setup affects new connections and future renewals only.</p>}
        <Button variant="primary" type="submit" disabled={busy || !client.trim() || !secret.trim()}>
          {busy ? "Checking banks…" : "Save and check banks"}
        </Button>
        {!settings && !renewal && <Button variant="ghost" type="button" onClick={() => setSelected("")}>
          Choose a different bank
        </Button>}
      </form> : url ? <form className="grid gap-4" onSubmit={e => {
        e.preventDefault();
        void run(async () => {
          try {
            const connection = await api.post("/api/v1/banking/uk/finish", {
              body: { redirect: redirect.trim(), state: new URL(url).searchParams.get("state")! },
            });
            onConnected(connection);
          } finally { setRedirect(""); }
        });
      }}>
        <a href={url} target="_blank" rel="noreferrer"
          className="flex items-center justify-center gap-2 bg-fg text-bg rounded-lg py-3 font-medium">
          Continue to {bank?.name} <ArrowUpRight className="size-4" />
        </a>
        <p>Approve access with your bank in the new tab. When TrueLayer displays your code,
          copy the full address from the address bar and paste it here within 10 minutes.</p>
        <Field label="TrueLayer return address" hint="Keep this address private.">
          {id => <Input id={id} required autoComplete="off" type="password"
            value={redirect} onChange={e => setRedirect(e.target.value)} />}</Field>
        <Button variant="primary" type="submit" disabled={busy || !redirect.trim()}>
          {busy ? "Checking access…" : "Finish connection"}
        </Button>
        <Button variant="ghost" type="button" disabled={busy} onClick={back}>Restart consent</Button>
      </form> : selected ? <>
        {selected === "ob-starling" && !renewal && <Button variant="primary"
          onClick={() => onDirect("starling")}>Use a Starling personal access token</Button>}
        {data?.verified && bank ? <>
          <p className="flex gap-2 text-fg-muted"><ShieldCheck className="size-4 shrink-0 text-positive" />
            Approve access through TrueLayer. You can revoke consent at your bank.</p>
          {(["accounts", "cards"] as const).filter(product => bank.products.includes(product)
            && (!renewal || renewal.bank_route === selected + "/" + product)).map(product =>
            <Button key={product} disabled={busy} variant="secondary" onClick={() => start(product)}>
              {product === "cards" ? "Connect credit cards" : "Connect bank accounts"}
            </Button>)}
        </> : data?.configured && !data.verified ? <p>Could not verify availability.
          Check your Open Banking setup or retry later.</p> : data && !bank && selected !== "ob-starling"
          ? <p>This bank is unavailable for your app. You can still import a statement.</p> : null}
        {directory.loading && <p>Checking banks…</p>}
        {directory.error && <p role="alert">{directory.error}</p>}
        <Button variant="ghost" disabled={busy} onClick={() => setSettings(true)}>Open Banking setup</Button>
      </> : <>
        <div className="relative">
          <Search className="absolute top-1/2 left-3 -translate-y-1/2 size-4 text-fg-muted" />
          <Input aria-label="Search banks" placeholder="Search banks and cards" className="pl-9"
            value={query} onChange={e => setQuery(e.target.value)} />
        </div>
        <div className="text-fg-muted text-[12px]" role="status">
          {directory.loading ? "Checking banks…" : directory.error ? "Bank directory unavailable."
            : data?.verified ? "Showing banks enabled for your app and Starling direct."
            : data?.configured ? "Directory offline. Open Banking access needs verification."
            : "Starling connects directly. Other banks require Open Banking setup."}
          {(directory.error || (data?.configured && !data.verified)) &&
            <button className="ml-2 underline" onClick={() => { setSaved(null); directory.refetch(); }}>Retry</button>}
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 max-h-[40vh] overflow-y-auto scrollbar-thin p-1">
          {matches.map(b => <button key={b.id} aria-label={b.name}
            onClick={() => {
              if (b.id === "ob-starling" && !data?.verified) return onDirect("starling");
              setSelected(b.id); setError("");
            }}
            className="flex items-center gap-2.5 rounded-xl border border-border px-3 py-3 text-left hover:bg-surface-2">
            <span aria-hidden className="shrink-0 grid place-items-center rounded-lg bg-surface-2 text-[10.5px] font-semibold size-9"
              style={{ backgroundColor: `hsl(${(b.name.charCodeAt(0) * 47 + b.name.charCodeAt(1) * 7) % 360} 70% 55% / 0.16)` }}>
              {initials(b)}
            </span>
            <span className="min-w-0 flex-1"><span className="block font-medium">{b.name}</span>
              <span className="block text-[11.5px] text-fg-muted">
                {b.id === "ob-starling" ? "Direct connection" : products(b)}
              </span></span><ChevronRight className="size-3.5 shrink-0 text-fg-subtle" />
          </button>)}
        </div>
        {!matches.length && !directory.loading && <p>No matching bank. Import a statement to get started.</p>}
        <button className="text-left text-[12px] text-fg-muted hover:underline"
          onClick={() => onDirect("enable_banking")}>Already have an Enable Banking session?</button>
      </>}
    </div>
  </Dialog>;
}
