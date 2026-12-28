import { useState } from "react";
import type { ExpenseSnapshot } from "../types";

export type Answers = Record<string, {anchor_id: string | null; anchor_revision?:number; new_product?:string; reject?:boolean; remember: boolean}>;

export function ReceiptChoices({ productReview, answers, setAnswers }: {
  productReview: NonNullable<ExpenseSnapshot["product_review"]>;
  answers: Answers;
  setAnswers: (answers: Answers) => void;
}) {
  const [queries, search] = useState<Record<string,string>>({});
  return (
    <section aria-label="Product choices" className="receipt-choices">
      <strong>{productReview.lines.filter(line => line.proposed).length} of {productReview.lines.length} matched</strong>
      <p>Choices apply once unless you select Remember. Save progress before leaving.</p>
      {productReview.lines.map((line, index) => {
        const answer = answers[line.item_id];
        const query = queries[line.item_id] ?? "";
        const matches = (productReview.catalogue ?? []).filter(o =>
          !line.options.some(x => x.anchor_id === o.anchor_id) &&
          (answer?.anchor_id === o.anchor_id || (query.trim() && o.label.toLowerCase().includes(query.toLowerCase())))
        );
        const controls = <>
          {!!productReview.catalogue?.length && <input type="search" placeholder="Find a previous product"
            aria-label={`Find product for line ${index+1}`} value={query}
            onChange={e => search({...queries, [line.item_id]:e.target.value})}/>}
          <select style={{maxWidth:"100%"}} aria-label={`Product for line ${index+1}`}
            value={answer ? answer.new_product != null ? "new" : answer.reject ? "reject" : answer.anchor_id ?? "unknown" : ""}
            onChange={event => {
              const value = event.currentTarget.value;
              const next = {...answers};
              if (value === "new") next[line.item_id] = {anchor_id:null,new_product:"",remember:false};
              else if (value === "reject" || value === "unknown") next[line.item_id] = {anchor_id:null,reject:value==="reject",remember:false};
              else if (value) next[line.item_id] = {anchor_id:value,remember:false,
                anchor_revision:[...matches,...line.options].find(o=>o.anchor_id===value)?.anchor_revision};
              else delete next[line.item_id];
              setAnswers(next);
            }}>
            <option value="">{line.proposed?.label ?? "Choose product"}</option>
            {line.options.map(o => <option key={o.anchor_id} value={o.anchor_id}>{o.label} ({o.basis})</option>)}
            {matches.map(o => <option key={o.anchor_id} value={o.anchor_id}>{o.label}</option>)}
            <option value="new">Other product</option>
            <option value="reject">Reject for this purchase</option>
            <option value="unknown">Unknown</option>
          </select>
          {answer?.new_product != null && <input aria-label="Reviewed product name" value={answer.new_product}
            maxLength={160} placeholder="Reviewed product name"
            onChange={e=>setAnswers({...answers,[line.item_id]:{...answer,new_product:e.target.value,remember:false}})}/>}
          {(answer?.anchor_id || answer?.new_product) && <label><input type="checkbox" checked={answer.remember}
            onChange={event => setAnswers({...answers,[line.item_id]:{...answer,remember:event.target.checked}})} />
            Remember at this store</label>}
        </>;
        return line.proposed ? <details key={line.item_id}>
          <summary>{line.raw} · {line.proposed.label}</summary>{line.proposed.basis} {controls}
        </details> : <div className="receipt-choice" key={line.item_id}><p>{index+1}. {line.raw} · {line.reason}</p>{controls}</div>;
      })}
    </section>
  );
}
