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
  "ob-lloyds": "Halifax", "ob-rbs": "RBS", "ob-transferwise": "TransferWise",
};

const accessNotes: Record<string, string> = {
  "ob-monzo": "Monzo reserves its developer API for personal projects. Use Open Banking for automatic sync.",
  "ob-transferwise": "Wise personal tokens cannot download statements for UK accounts.",
  "ob-revolut": "Revolut’s direct Business API does not cover personal accounts.",
  "ob-lloyds": "Halifax uses Lloyds for new Open Banking connections.",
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
  // A directory listing alone never authorises a connection. Keep unsupported
  // banks searchable without inheriting products from the offline catalogue.
  const available = data?.institutions ?? [];
  const banks = [...available, ...(data?.statement_only ?? [])];
  if (!banks.some(b => b.id === "ob-starling")) {
    banks.push({ id: "ob-starling", name: "Starling", products: [] });
  }
  const bank = banks.find(b => b.id === selected);
  const matches = banks.filter(b => [b.name, b.id.slice(3), aliases[b.id] ?? ""]
    .some(s => normalise(s).includes(normalise(query))))
    .sort((a, b) => a.name.localeCompare(b.name));
  function enabled(id: string) {
    return data?.verified ? available.find(b => b.id === id) : undefined;
  }
  const direct = selected === "ob-starling" && !renewal;
  const options = (["accounts", "cards"] as const).filter(product =>
    enabled(selected)?.products.includes(product)
    && (!renewal || renewal.bank_route === selected + "/" + product));
  const preferImport = selected && !settings && !direct && !options.length && !directory.loading;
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
  const title = settings ? "Set up UK Open Banking" : selected
    ? (renewal ? "Renew " : "Connect ") + (bank?.name ?? renewal?.label ?? "bank") : "Choose your bank";
  return <Dialog open onOpenChange={o => { if (!o && !busy) onClose(); }}
    title={title} description={settings ? "One-time household setup by an administrator."
      : selected ? "Choose how to bring transactions into Family Finance."
      : "Find a UK bank, building society or credit card provider."}
    footer={<div className="flex flex-wrap items-center justify-between gap-2 w-full">
      {selected || settings ? <Button variant="ghost" disabled={busy} onClick={back}>
        {renewal && !settings && !url ? "Cancel" : "Back"}
      </Button> : <Button variant="ghost" size="sm" onClick={() => setSettings(true)}>
        <Settings2 /> Open Banking setup
      </Button>}
      <Link className={preferImport
          ? "inline-flex items-center gap-2 text-[13px] font-medium bg-fg text-bg rounded-lg px-3 py-2"
          : "inline-flex items-center gap-2 text-[13px] font-medium hover:underline"}
        to="/transactions?import=statement"><FileUp className="size-4" /> Import a statement</Link>
    </div>}>
    <div className="grid gap-3 text-[13px]">
      {error && <p role="alert" className="text-negative">{error}</p>}
      {settings ? <form className="grid gap-4" onSubmit={e => {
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
        <p>For automatic sync through TrueLayer, you need a dedicated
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
        {direct && <>
          <p className="font-medium">Recommended · Direct connection</p>
          <p className="text-fg-muted">Use a read-only token for your own Starling account. No Open Banking provider needed.</p>
          <Button variant="primary" onClick={() => onDirect("starling")}>Connect directly to Starling</Button>
        </>}
        {accessNotes[selected] && <p className="text-fg-muted">{accessNotes[selected]}</p>}
        {options.length > 0 ? <>
          <p className="flex items-center gap-2 font-medium">
            <ShieldCheck className="size-4 shrink-0 text-positive" />
            {direct ? "Alternative" : renewal ? "Renew access" : "Recommended"} · Open Banking
          </p>
          <p className="text-fg-muted">Approve read-only access through TrueLayer. You can revoke consent at your bank.</p>
          {options.map(product =>
            <Button key={product} disabled={busy} variant={direct ? "secondary" : "primary"} onClick={() => start(product)}>
              {product === "cards" ? "Connect credit cards" : "Connect bank accounts"}
            </Button>)}
        </> : preferImport ? <>
          <p className="font-medium">Recommended · Statement import</p>
          <p className="text-fg-muted">{directory.error || (data?.configured && !data.verified)
            ? "We couldn’t check Open Banking availability. Import a statement now or try again later."
            : data?.configured
            ? "Your provider hasn’t enabled this bank or product. You can still import a statement."
            : "Import transactions now without a provider. For automatic sync, an administrator can check access with TrueLayer."}</p>
          {renewal && <p>Importing a statement won’t renew your connection.</p>}
        </> : null}
        {directory.loading && <p>Checking banks…</p>}
        {!direct && <Button variant="secondary" disabled={busy} onClick={() => setSettings(true)}>
          {data?.configured ? "Open Banking setup" : "Set up UK Open Banking"}
        </Button>}
        {!renewal && !direct && <button className="text-fg-muted hover:underline"
          onClick={() => onDirect("enable_banking")}>Already have an Enable Banking session?</button>}
      </> : <>
        <div className="relative">
          <Search className="absolute top-1/2 left-3 -translate-y-1/2 size-4 text-fg-muted" />
          <Input aria-label="Search banks" placeholder="Search banks and cards" className="pl-9"
            value={query} onChange={e => setQuery(e.target.value)} />
        </div>
        <div className="text-fg-muted text-[12px]" role="status">
          {directory.loading ? "Checking banks…" : directory.error ? "Bank directory unavailable."
            : data?.verified ? "Choose a bank to see your best available connection."
            : data?.configured ? "Directory offline. Open Banking access needs verification."
            : "Direct sync where available. Import statements without a provider."}
          {(directory.error || (data?.configured && !data.verified)) &&
            <button className="ml-2 underline" onClick={() => { setSaved(null); directory.refetch(); }}>Retry</button>}
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 max-h-[40vh] overflow-y-auto scrollbar-thin p-1">
          {matches.map(b => <button key={b.id} aria-label={b.name}
            onClick={() => {
              setSelected(b.id); setError("");
            }}
            className="flex items-center gap-2.5 rounded-xl border border-border px-3 py-3 text-left hover:bg-surface-2">
            <span aria-hidden className="shrink-0 grid place-items-center rounded-lg bg-surface-2 text-[10.5px] font-semibold size-9"
              style={{ backgroundColor: `hsl(${(b.name.charCodeAt(0) * 47 + b.name.charCodeAt(1) * 7) % 360} 70% 55% / 0.16)` }}>
              {initials(b)}
            </span>
            <span className="min-w-0 flex-1"><span className="block font-medium">{b.name}</span>
              <span className="block text-[11.5px] text-fg-muted">
                {b.id === "ob-starling" ? "Direct connection" : enabled(b.id)
                  ? "Open Banking · " + products(b)
                  : data && !data.configured ? "Import · Open Banking setup" : "Statement import"}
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
