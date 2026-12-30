import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { compactDate, money, quantityLabel, unitPrice } from "../format";
import { taxonomyGroupLabel } from "../taxonomy";
import type {
  BasketMode, BasketProduct, ExpenseDashboard, ItemPriceHistory, ItemPricePoint,
  PersonalBasketIndex, PriceChange,
} from "../types";
import "./PriceWatch.css";

type Channel = NonNullable<PersonalBasketIndex["channel"]>;
type View = BasketMode | "deals";
type Product = BasketProduct | PriceChange;
type Trend = NonNullable<BasketProduct["trends"]>[number];
type Row = { product: Product; trend?: Trend };
export type PriceLoaders = {
  onLoadPersonalBasket?: (currency: string, mode: BasketMode, channel?: Channel) => Promise<PersonalBasketIndex>;
  onLoadPriceHistory: (key: string, currency: string, unit: string) => Promise<ItemPriceHistory | undefined>;
};
type Props = PriceLoaders & {
  dashboard: ExpenseDashboard;
  currency: string;
  setCurrency: (currency: string) => void;
  onFixMatches?: () => void;
};
const tabs = { deals: "Deals", my_inflation: "My Inflation", what_i_paid: "What I Paid" };
const channels = { all: "All channels", in_store: "In store", online: "Online + delivery" };
const pct = (v: string | number) => Number(v).toFixed(1) + "%";
const signed = (n: number, digits: number) => {
  const rounded = Number(n.toFixed(digits));
  return (rounded > 0 ? "+" : rounded < 0 ? "−" : "") + Math.abs(rounded).toFixed(digits);
};
function Delta({ value }: { value?: string | number | null }) {
  if (value == null) return <small>Watching</small>;
  const n = Number(value);
  return <b className={n > 0 ? "bad" : n < 0 ? "good" : "mut"}>{n ? signed(n, 1) + "%" : "0%"}</b>;
}
function label(p: Product) {
  return p.label.replace(/^(?:Shell )?Regular gasoline$/i, "Regular gasoline")
    .replace(/^Roma Plum Tomatoes$/i, "Roma Tomatoes")
    .replace(/(\d+) capsules \1 ct$/i, "$1 capsules")
    .replace(/(\d+) pack \1 ct$/i, "$1 pack")
    .replace(/^Naked Nutrition Naked Whey 5LB 100% Grass-Fed Whey Protein$/i, "Naked Whey · 5 lb");
}
const rate = (p: Product, amount: string | number | null) =>
  unitPrice(amount, p.currency) + "/" + p.normalized_unit;
const store = (scope: string) => scope.split(" · ")[0] ?? scope;
const isDeal = (p: Product): p is PriceChange => "sample_size" in p;
function identity(p: Product) {
  return isDeal(p) ? p.identity_key.replace(/^product:/, "") + "@" + p.normalized_unit : p.identity_key;
}
function priceRange(p: Product, t: Trend) {
  return unitPrice(t.baseline, p.currency) + " → " + rate(p, t.current);
}
function impact({product: p, trend}: Row) {
  if (isDeal(p)) return 0;
  const total = p.trends?.reduce((s, t) => s + Number(t.reference), 0);
  return Math.abs(trend && total ? Number(p.weight) * Number(trend.change) * Number(trend.reference) / total * 100
    : Number(p.contribution_pp ?? 0));
}
function sortRows(a: Row, b: Row, alphabetical: boolean) {
  const x = a.product, y = b.product;
  if (alphabetical) return label(x).localeCompare(label(y));
  if (isDeal(x) && isDeal(y)) {
    return Math.min(0, Number(x.delta_percent ?? 0)) - Math.min(0, Number(y.delta_percent ?? 0))
      || y.current_date.localeCompare(x.current_date);
  }
  return impact(b) - impact(a);
}

function ProductButton({row, open}: {row: Row; open: (r: Row) => void}) {
  const {product: p, trend} = row;
  const trends = isDeal(p) ? [] : p.trends ?? [];
  const first = trend ?? trends[0];
  const sub = isDeal(p) ? [p.current_merchant, compactDate(p.current_date)].filter(Boolean).join(" · ")
    : !trend && trends.length > 1 ? trends.length + " store comparisons"
    : first ? priceRange(p, first) : p.merchant_name || "Recorded prices";
  return <button type="button" className="prod" onClick={() => open(row)}>
    <span className="name"><b>{label(p)}</b><small>{sub}
      {trend && " · " + trend.scope.split(" · ").slice(2).join(" · ")}</small></span>
    <span className="tail"><Delta value={trend ? Number(trend.change) * 100 : p.delta_percent} />
      {isDeal(p) && <span className="amount">{rate(p, p.current_price)}</span>}</span>
  </button>;
}

function Chart({ product, data }: {product: Product; data: [string, number][]}) {
  if (data.length < 2) return null;
  const values = data.map(d => d[1]);
  const low = Math.min(...values), high = Math.max(...values);
  const points = values.map((y,i) => [6 + 288*i/(values.length-1), high === low ? 42 : 75-64*(y-low)/(high-low)]);
  const color = values[values.length-1]! > values[0]! ? "var(--danger)" : "var(--success)";
  return <>
    <svg className="chart" viewBox="0 0 300 84" role="img" aria-label="Unit price by purchase date">
      <path d="M5 11h290M5 43h290M5 75h290" stroke="var(--border-strong)" strokeDasharray="3 5"/>
      <polyline fill="none" stroke={color} strokeWidth="2.6" strokeLinejoin="round" points={points.map(p=>p.join(",")).join(" ")} />
      {points.map(([x,y],i) => <circle key={i} cx={x} cy={y} r="3.5" fill={color}>
        <title>{compactDate(data[i]![0])} · {rate(product,values[i]!)}</title>
      </circle>)}
    </svg>
    <div className="flex"><small>{compactDate(data[0]![0])}</small><small>{compactDate(data[data.length-1]![0])}</small></div>
  </>;
}

function Entry({name, detail, value}: {name: React.ReactNode; detail?: React.ReactNode; value: React.ReactNode}) {
  return <div className="entry"><div className="name">{name}{detail && <small>{detail}</small>}</div>
    <div className="tail">{value}</div></div>;
}
function Comparison({row}: {row: Row}) {
  const {product: p, trend} = row;
  if (isDeal(p)) return null;
  const series = trend ? [trend] : p.trends ?? [];
  return <>
    {series.length > 1 && <div className="flex caption"><b>Combined change</b><Delta value={p.delta_percent}/></div>}
    {series.map(t => <div key={t.scope}>
      <div className="box"><b>{t.scope}</b>
        <div className="flex caption"><strong>{priceRange(p,t)}</strong><Delta value={Number(t.change)*100}/></div>
        {t.store_mix_changed && <small>Store or channel mix changed</small>}
        <Chart product={p} data={t.days.map(d=>[d.day, Number(d.paid)/Number(d.quantity)])}/>
      </div>
      <details open={series.length === 1 && t.days.length < 4}>
        <summary>Comparison dates · {t.days.length}</summary>
        {t.days.map((d,i) => <Entry key={d.day}
          name={<><b>{compactDate(d.day)}</b> · {i<t.sample_size ? "Early" : i>=t.days.length-t.sample_size ? "Recent" : "Other"}</>}
          detail={d.stores.map(store).join(", ") + " · " + quantityLabel({quantity:d.quantity, unit:p.normalized_unit}) + " · "
            + money(d.paid,p.currency) + (d.estimated ? " · ≈ promo" : d.promotion ? " · promo" : "")}
          value={rate(p, Number(d.paid)/Number(d.quantity))}/>)}
      </details>
    </div>)}
    {p.weight != null && p.contribution_pp != null && <details>
      <summary>Impact on basket</summary>
      <Entry name="Product weight" value={pct(Number(p.weight)*100)}/>
      <Entry name="Contribution across stores" value={signed(Number(p.contribution_pp),2)+" pp"}/>
      <p>Percentage points measure how much this product contributed to the overall change.</p>
    </details>}
  </>;
}

function ProductDetails({row, load}: {row: Row; load: Props["onLoadPriceHistory"]}) {
  const p = row.product;
  const [history, setHistory] = useState(false);
  const [points, setPoints] = useState<ItemPricePoint[]>();
  const [failed, setFailed] = useState(false);
  const [attempt, retry] = useState(0);
  const back = useRef<HTMLButtonElement>(null);
  const historyButton = useRef<HTMLButtonElement>(null);
  const returning = useRef(false);
  const requested = isDeal(p) || history;
  const key = isDeal(p) ? p.identity_key : "basket:" + p.identity_key;
  useEffect(() => {
    if (!requested || points) return;
    let active = true;
    setFailed(false);
    Promise.resolve(load(key,p.currency,p.normalized_unit)).then(result => {
      if (!active) return;
      if (!result || result.identity_key !== key) { setFailed(true); return; }
      const series = result.series.find(s => s.currency === p.currency && s.normalized_unit === p.normalized_unit);
      setPoints([...(series?.points ?? [])].sort((a,b)=>b.transaction_date.localeCompare(a.transaction_date)));
    }).catch(()=>{ if(active) setFailed(true); });
    return () => {active = false;};
  }, [requested, key, p.currency, p.normalized_unit, load, points, attempt]);
  useLayoutEffect(()=>{
    if (history) back.current?.focus({preventScroll:true});
    else if (returning.current) historyButton.current?.focus({preventScroll:true});
    returning.current = history;
    document.getElementById("pw-sheet")?.scrollTo?.(0,0);
  },[history]);
  if (history) return <>
    <button type="button" className="back" ref={back} onClick={()=>setHistory(false)}>‹ Back to comparison</button>
    <h3>Price history</h3>
    <p>Receipt prices across all stores and channels, including purchases outside this comparison.</p>
    {failed ? <button type="button" className="jump" onClick={()=>retry(attempt+1)}>Retry receipt history</button>
      : !points ? "Loading receipt prices…" : !points.length ? "No receipt prices available."
      : points.map(d=><Entry key={d.transaction_item_id} name={<b>{d.merchant_name || "Unknown store"}</b>}
        detail={compactDate(d.transaction_date)+(d.purchase_channel ? " · "+d.purchase_channel.replaceAll("_"," ") : "")}
        value={rate(p,d.normalized_unit_price_amount)}/>)}
  </>;
  return <>
    <button type="button" className="jump history" ref={historyButton} onClick={()=>setHistory(true)}>View price history</button>
    {isDeal(p) ? <>
      <div className="box"><div className="flex"><b>{rate(p,p.current_price)}</b><Delta value={p.delta_percent}/></div>
        <small>{p.current_merchant} · {compactDate(p.current_date)}</small>
        <Chart product={p} data={points?.length ? [...points].reverse().map(d=>[d.transaction_date,Number(d.normalized_unit_price_amount)])
          : p.previous_date && p.previous_price != null ? [[p.previous_date, Number(p.previous_price)],[p.current_date, Number(p.current_price)]] : []}/>
      </div>
      <Entry name="Previous" detail={p.previous_date && [p.previous_merchant,compactDate(p.previous_date)].filter(Boolean).join(" · ")}
        value={p.previous_price != null ? rate(p,p.previous_price) : "First purchase"}/>
      <Entry name="Lowest recorded" detail={[p.best_merchant,compactDate(p.best_date)].filter(Boolean).join(" · ")} value={rate(p,p.best_price)}/>
    </> : <Comparison row={row}/>}
  </>;
}

function Sheet({ title, children, close }: {title: string; children: React.ReactNode; close: () => void}) {
  const ref = useRef<HTMLDialogElement>(null);
  const start = useRef<number | undefined>(undefined);
  useLayoutEffect(() => {
    const dialog = ref.current!;
    const origin = document.activeElement;
    if (dialog.showModal) dialog.showModal();
    else dialog.setAttribute("open", "");
    return () => {
      dialog.close?.();
      if (origin instanceof HTMLElement) origin.focus({preventScroll:true});
    };
  }, []);
  return createPortal(<dialog id="pw-sheet" ref={ref} aria-labelledby="pw-title"
    onCancel={e=>{ e.preventDefault(); close(); }}
    onClick={e=>{if(e.target===e.currentTarget && e.clientY < e.currentTarget.getBoundingClientRect().top)close();}}>
    <header onTouchStart={e=>{start.current=e.touches[0]!.clientY;}}
      onTouchEnd={e=>{if(start.current!=null && e.changedTouches[0]!.clientY-start.current>60)close();}}>
      <div className="grip"/><div className="flex"><h2 id="pw-title">{title}</h2>
        <button type="button" className="circle" onClick={close} aria-label="Close">✕</button></div>
    </header>
    <div className="pw-content">{children}</div>
  </dialog>,document.body);
}

function About({view, index, channel, period}: {view: View; index?: PersonalBasketIndex; channel: Channel; period: string}) {
  return <>
    <b>{period}</b>
    {view==="deals" ? <p>Each drop compares the two latest recorded unit prices for a product, across stores. These are receipt prices. Current offers may differ. A single purchase is marked Watching.</p>
      : <p>{view==="my_inflation" ? "Compares each product at the same retailer, branch when known, and channel. Product offers count. General basket coupons stay out." : "Combines comparable purchases across stores. Switching stores or channels and using eligible basket coupons can change this result."} Up to three early dates and three recent dates are averaged separately. Earlier spending sets each product’s weight, capped when possible.</p>}
    {view==="my_inflation" && <p>By store shows each comparison under its retailer. The overall number counts each product once and blends its store changes by earlier spending.</p>}
    {index && <>
      <h3>Coverage · {channels[channel]}</h3>
      <p>{money(index.covered_spend,index.currency)} of {money(index.total_tracked_spend,index.currency)} tracked. {index.confidence_reasons?.join(" · ")}</p>
      {!!index.comparison_coverage?.reasons && <h3>Excluded lines</h3>}
      {Object.entries(index.comparison_coverage?.reasons ?? {}).map(([k,c])=><Entry key={k} name={k.replaceAll("_"," ")} value={c}/>)}
    </>}
  </>;
}

export function PriceWatch({dashboard,currency,setCurrency,onFixMatches,onLoadPersonalBasket,onLoadPriceHistory}: Props) {
  const [view, setView] = useState<View>(onLoadPersonalBasket ? "my_inflation" : "deals");
  const [channel, setChannel] = useState<Channel>("all");
  const [alphabetical, setAlphabetical] = useState(false);
  const [grouped, setGrouped] = useState(false);
  const [query,setQuery] = useState("");
  const [sheet,setSheet] = useState<Row | "info">();
  const [attempt,retry] = useState(0);
  const [response,setResponse] = useState<{key:string; value?:PersonalBasketIndex}>();
  const requestKey=[currency,view,channel,attempt].join(":");
  const deals = view==="deals";
  const same = view==="my_inflation";
  const result = !deals && response?.key===requestKey ? response : undefined;
  const index = result?.value;
  useEffect(()=>{
    if(view==="deals" || !onLoadPersonalBasket)return;
    let active=true;
    const request = channel==="all" ? onLoadPersonalBasket(currency,view) : onLoadPersonalBasket(currency,view,channel);
    request.then(data=>{
      if (!active) return;
      if ((data.currency && data.currency!==currency) || (data.mode && data.mode!==view) ||
          (data.channel ?? "all")!==channel) throw new Error("Comparison changed");
      setResponse({key:requestKey,value:data});
    }).catch(()=>{ if(active)setResponse({key:requestKey}); });
    return ()=>{active=false;};
  },[requestKey,view,currency,channel,onLoadPersonalBasket]);

  const period = deals ? "Receipts through " + compactDate(dashboard.window.current_end) + ", " + dashboard.window.current_end.slice(0,4)
    : index?.window_start && index.window_end
      ? compactDate(index.window_start) + (index.window_start.slice(0,4) === index.window_end.slice(0,4) ? "" : ", " + index.window_start.slice(0,4))
        + " – " + compactDate(index.window_end) + ", " + index.window_end.slice(0,4)
      : "";
  const prices = dashboard.price_changes.filter(c=>c.currency===currency);
  const categories = new Map(prices.map(p=>[identity(p),p.taxonomy_key]));
  const products: Product[] = deals ? prices : (index?.products || []);
  const n = products.length;
  const coverage = deals ? dashboard.price_coverage : index?.comparison_coverage;
  const needsReview = coverage?.eligible_items===0 && (coverage.reasons?.unresolved_identity || coverage.reasons?.unresolved_product_type);
  const q=query.trim().toLowerCase();
  const matches=products.filter(p=>(label(p)+" "+p.label+" "+identity(p).replaceAll("-"," ")).toLowerCase().includes(q));
  const sections=new Map<string,Row[]>();
  for(const p of matches){
    const trends=grouped && same && !isDeal(p) && p.trends?.length ? p.trends : [undefined];
    for(const trend of trends){
      const category=p.taxonomy_key ?? categories.get(identity(p));
      const group=!grouped ? "" : trend ? store(trend.scope) : same ? "Other" : (category && taxonomyGroupLabel(category)) || "Other";
      const rows=sections.get(group) ?? [];
      rows.push({product:p,trend});
      sections.set(group,rows);
    }
  }
  const drops = prices.filter(p=>p.sample_size>1 && Number(p.delta_percent)<0).length;
  return <div id="pw">
    <div className="panel-heading">
      <div className="flex"><h2>Price Watch</h2><button type="button" className="circle" aria-label={"About "+tabs[view]} onClick={()=>setSheet("info")}>i</button></div>
      <div className="trend-currencies currency" aria-label="Price Watch currency">
        {dashboard.totals.map(t=><button type="button" key={t.currency} className={currency===t.currency?"active":""}
          onClick={()=>{setCurrency(t.currency);setQuery("");}}>{t.currency}</button>)}
      </div>
    </div>
    <div className="price-view-bar"><div className="view-toggle" role="group" aria-label="Price Watch view">
      {(Object.keys(tabs) as View[]).map(k=><button type="button" key={k} aria-pressed={k===view} className={k===view?"active":""}
        onClick={()=>{setView(k);setGrouped(false);setAlphabetical(false);setQuery("");}}>{tabs[k]}</button>)}
    </div></div>
    <section className="hero" aria-label="Price Watch insights">
      <div className="flex"><b>{deals?"Latest vs previous":same?"Same store & channel":"Across stores"}</b>
        {deals ? <small>All channels</small> :
          <select aria-label="Purchase channel" value={channel} onChange={e=>{setChannel(e.target.value as Channel);setQuery("");}}>
            {Object.entries(channels).map(([k,v])=><option key={k} value={k}>{v}</option>)}
          </select>}
      </div>
      {!deals && onLoadPersonalBasket && !result ? <p>Comparing your repeat purchases…</p>
        : !deals && !index ? <><p>This did not load</p><button type="button" onClick={()=>retry(attempt+1)}>Retry comparison</button></>
        : !n ? (deals || channel==="all") && needsReview ? <><h3>Product matches need review</h3>
          {onFixMatches && <button type="button" className="text-button" onClick={onFixMatches}>Fix matches</button>}</>
        : <><h3>{deals ? "No trackable prices in "+currency+" yet" : "No repeat matches"}</h3>
           <small>{!deals && channel!=="all"?"Try All channels to see more purchases.":"Add more itemized purchases to compare prices."}</small></>
        : deals ? <><div className="stat good">{drops}</div>Price {drops===1?"drop":"drops"} in your receipts</>
        : index && <>
          {n===1 ? <><h3>{label(products[0]!)} only</h3>No basket trend</> :
            <><div className="stat"><Delta value={index.overall_delta_percent}/></div>
              {!index.mode?"Legacy · blended prices":same?"Same-product price change":"Change in prices you paid"}</>}
          <div className="bar"><i style={{width:pct(index.coverage_percent)}}/></div>
          <div className="flex"><b>{pct(index.coverage_percent)} covered</b><small>{index.confidence==="high"?"High confidence":"Low confidence"}</small></div>
          {!!index.estimated_lines && <small>≈ Includes estimated promo shares</small>}
        </>}
    </section>
    {n>0 && <>
      <div className="groupbar">
        {["By product",same?"By store":"By category"].map((text,i)=><button type="button" key={text}
          className={grouped===Boolean(i)?"sel":""} aria-pressed={grouped===Boolean(i)} onClick={()=>setGrouped(Boolean(i))}>{text}</button>)}
      </div>
      <div className="flex"><b>{deals?"Tracked prices":"Products"} · {matches.length}</b>
        <select aria-label="Sort products" value={alphabetical?"name":"default"} onChange={e=>setAlphabetical(e.target.value==="name")}>
          <option value="default">{deals?"Drops first":"Biggest impact"}</option><option value="name">A–Z</option>
        </select>
      </div>
      <input type="search" placeholder="Search products" aria-label="Search products" value={query} onChange={e=>setQuery(e.target.value)}/>
      <div key={requestKey}>
        {[...sections].sort(([a],[b])=>a.localeCompare(b)).map(([name,rows])=>{
          const buttons=rows.sort((a,b)=>sortRows(a,b,alphabetical)).map(row=>
            <ProductButton key={identity(row.product)+row.trend?.scope} row={row} open={setSheet}/>);
          return grouped ? <details key={name+q} open={Boolean(q)}>
            <summary>{name} · {new Set(rows.map(r=>r.product)).size}</summary>{buttons}
          </details> : buttons;
        })}
        {!matches.length && <p>No matching products</p>}
      </div>
    </>}
    {period && <footer>{period}</footer>}
    {sheet && <Sheet close={()=>setSheet(undefined)} title={sheet==="info"?tabs[view]:label(sheet.product)}>
      {sheet==="info"?<About period={period} view={view} index={index} channel={channel}/>:<ProductDetails row={sheet} load={onLoadPriceHistory}/>}
    </Sheet>}
  </div>;
}
