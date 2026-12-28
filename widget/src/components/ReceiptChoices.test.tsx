import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { ReceiptChoices, type Answers } from "./ReceiptChoices";

function Fixture() {
  const [answers, setAnswers] = useState<Answers>({});
  const lines = ["a","b"].map(item_id => ({
    item_id, raw: "BEV", reason: "Which pack?", state: "ambiguous",
    options: ["946 mL", "1.89 L"].map(label => ({ label, anchor_id: label, basis: "history" })),
  }));
  return <ReceiptChoices productReview={{ token:"test", lines }} answers={answers} setAnswers={setAnswers} />;
}

it("keeps duplicate lines independent and clears remember on changes", () => {
  render(<Fixture />);
  const first = screen.getByLabelText("Product for line 1");
  const second = screen.getByLabelText("Product for line 2");
  expect(screen.queryByRole("checkbox")).toBeNull();
  fireEvent.change(first, {target:{value:"946 mL"}});
  expect(second).toHaveValue("");
  expect(screen.getByRole("checkbox")).not.toBeChecked();
  fireEvent.click(screen.getByRole("checkbox"));
  expect(screen.getByRole("checkbox")).toBeChecked();
  fireEvent.change(first, {target:{value:"1.89 L"}});
  expect(screen.getByRole("checkbox")).not.toBeChecked();
  fireEvent.change(first, {target:{value:"unknown"}});
  expect(screen.queryByRole("checkbox")).toBeNull();
});
