import { act, fireEvent, render, screen } from "@testing-library/react";
import {
  CONFIRM_REVERT_MS,
  CONFIRM_SETTLE_MS,
  ConfirmButton,
} from "./ConfirmButton";

// The inline confirm: the button arms on first click, fires onConfirm on a
// deliberate second one, and reverts on Cancel, on Escape or by itself
// without firing. A second click that comes too soon to be deliberate (a
// double-click, a held key) confirms nothing.

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

const button = (name: string) => screen.queryByRole("button", { name });
const click = (name: string) => fireEvent.click(button(name)!);
const pass = (ms: number) =>
  act(() => {
    vi.advanceTimersByTime(ms);
  });
// Let the action's promise settle.
const settle = () => act(async () => {});

function renderButton(props: { disabled?: boolean } = {}) {
  const onConfirm = vi.fn();
  const view = render(
    <ConfirmButton label="Restart" onConfirm={onConfirm} {...props} />,
  );
  const rerender = (next: { disabled?: boolean }) =>
    view.rerender(
      <ConfirmButton label="Restart" onConfirm={onConfirm} {...next} />,
    );
  return { onConfirm, rerender };
}

test("arms on click, fires onConfirm on a later confirm click", async () => {
  const { onConfirm } = renderButton();

  click("Restart");
  expect(onConfirm).not.toHaveBeenCalled();
  pass(CONFIRM_SETTLE_MS);
  click("Confirm?");
  await settle();
  expect(onConfirm).toHaveBeenCalledTimes(1);
  // Done: back to the button that arms.
  expect(button("Restart")).not.toBeNull();
  expect(button("Confirm?")).toBeNull();
});

test("the second click of a double-click doesn't confirm", async () => {
  const { onConfirm } = renderButton();

  // The confirm button appears where the arming one was, under the pointer.
  click("Restart");
  click("Confirm?");
  pass(CONFIRM_SETTLE_MS - 1);
  click("Confirm?");
  await settle();
  expect(onConfirm).not.toHaveBeenCalled();
  // Still armed, for a click that is meant.
  pass(1);
  click("Confirm?");
  await settle();
  expect(onConfirm).toHaveBeenCalledTimes(1);
});

test("focus goes to Cancel, so a held Enter can't reach the confirm button", () => {
  const { onConfirm } = renderButton();

  click("Restart");
  expect(document.activeElement).toBe(button("Cancel"));
  // The repeat of the key that armed it presses the button in focus.
  fireEvent.click(document.activeElement!);
  expect(onConfirm).not.toHaveBeenCalled();
  expect(button("Restart")).not.toBeNull();
});

test("each arming waits afresh before its confirm takes a press", async () => {
  const { onConfirm } = renderButton();

  click("Restart");
  pass(CONFIRM_SETTLE_MS);
  click("Cancel");
  // Armed again by a double-click: the first arming's wait doesn't count.
  click("Restart");
  click("Confirm?");
  await settle();
  expect(onConfirm).not.toHaveBeenCalled();
});

test("Cancel reverts without firing", () => {
  const { onConfirm } = renderButton();

  click("Restart");
  click("Cancel");
  expect(onConfirm).not.toHaveBeenCalled();
  // Back to the single armed-able button.
  expect(button("Restart")).not.toBeNull();
  expect(button("Confirm?")).toBeNull();
});

test("Escape cancels the armed confirm", () => {
  const { onConfirm } = renderButton();

  click("Restart");
  // Escape goes to the button in focus, and the group around it reverts.
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  expect(button("Confirm?")).toBeNull();
  expect(onConfirm).not.toHaveBeenCalled();
  expect(button("Restart")).not.toBeNull();

  // Other keys leave it armed.
  click("Restart");
  fireEvent.keyDown(document.activeElement!, { key: "a" });
  expect(button("Confirm?")).not.toBeNull();
});

test("an armed confirm left alone reverts by itself", () => {
  const { onConfirm } = renderButton();

  click("Restart");
  pass(CONFIRM_REVERT_MS - 1);
  expect(button("Confirm?")).not.toBeNull();
  pass(1);
  expect(button("Confirm?")).toBeNull();
  expect(button("Restart")).not.toBeNull();
  expect(onConfirm).not.toHaveBeenCalled();
});

test("an action under way is not reverted, cancelled or fired twice", async () => {
  let finish: () => void = () => {};
  const onConfirm = vi.fn(
    () => new Promise<void>((done) => (finish = done)),
  );
  render(<ConfirmButton label="Restart" onConfirm={onConfirm} />);

  click("Restart");
  pass(CONFIRM_SETTLE_MS);
  click("Confirm?");
  const working = button("Working…") as HTMLButtonElement;
  expect(working.disabled).toBe(true);
  expect((button("Cancel") as HTMLButtonElement).disabled).toBe(true);
  fireEvent.keyDown(working, { key: "Escape" });
  expect(button("Working…")).not.toBeNull();

  // However long it takes.
  pass(CONFIRM_REVERT_MS * 2);
  expect(button("Working…")).not.toBeNull();
  expect(onConfirm).toHaveBeenCalledTimes(1);

  finish();
  await settle();
  expect(button("Restart")).not.toBeNull();
});

test("an armed confirm goes dead when the action becomes unavailable", async () => {
  const { onConfirm, rerender } = renderButton();

  click("Restart");
  pass(CONFIRM_SETTLE_MS);
  rerender({ disabled: true });
  const confirm = button("Confirm?") as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);
  click("Confirm?");
  await settle();
  expect(onConfirm).not.toHaveBeenCalled();
  // Cancel still works, and what comes back is the disabled button.
  click("Cancel");
  expect((button("Restart") as HTMLButtonElement).disabled).toBe(true);
});

test("the danger style is carried by both the arming and the confirm button", () => {
  render(<ConfirmButton label="Flush" onConfirm={() => {}} danger />);
  expect(button("Flush")!.className).toBe("danger");
  click("Flush");
  expect(button("Confirm?")!.className).toBe("confirm-yes danger");
});
