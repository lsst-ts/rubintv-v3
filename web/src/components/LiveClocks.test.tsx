import { render, screen } from "@testing-library/react";
import { LiveClocks } from "./LiveClocks";

beforeEach(() => {
  vi.useFakeTimers();
  // Fix "now" to a known UTC instant: 2026-05-01T14:01:23Z.
  vi.setSystemTime(Date.UTC(2026, 4, 1, 14, 1, 23));
});
afterEach(() => vi.useRealTimers());

test("UTC clock always shows", () => {
  render(<LiveClocks sinceLabel={null} lastImage={null} />);
  expect(screen.getByText("UTC")).toBeDefined();
  expect(screen.getByText("14:01:23")).toBeDefined();
});

test("the clocks are not a live region, which would be read out each second", () => {
  const { container } = render(
    <LiveClocks
      sinceLabel="Time since last image"
      lastImage="2026-05-01T13:58:12"
    />,
  );
  expect(screen.queryByRole("status")).toBeNull();
  expect(container.querySelector("[aria-live], [role]")).toBeNull();
});

test("time-since clock shows elapsed from Date begin when a label is given", () => {
  // Date begin is TAI: 13:58:12 TAI is 13:57:35 UTC, 3m 48s before now.
  render(
    <LiveClocks
      sinceLabel="Time since last image"
      lastImage="2026-05-01T13:58:12"
    />,
  );
  expect(screen.getByText("Time since last image")).toBeDefined();
  expect(screen.getByText("00:03:48")).toBeDefined();
});

test("time-since clock counts the 37 s TAI leads UTC by", () => {
  // A Date begin whose digits equal the UTC clock's was 37 s ago.
  render(
    <LiveClocks
      sinceLabel="Time since last image"
      lastImage="2026-05-01T14:01:23"
    />,
  );
  expect(screen.getByText("00:00:37")).toBeDefined();
});

test("time-since clock reads zero for an image newer than the clock", () => {
  // 14:02:10 TAI is 14:01:33 UTC, ten seconds ahead of this clock (a browser
  // running slow): it reads zero, not a negative time.
  render(
    <LiveClocks
      sinceLabel="Time since last image"
      lastImage="2026-05-01T14:02:10"
    />,
  );
  expect(screen.getByText("00:00:00")).toBeDefined();
});

test("time-since clock stays HH:MM:SS just short of three days", () => {
  // One second under 3 days (14:02:01 TAI is 14:01:24 UTC) → 71:59:59.
  render(
    <LiveClocks
      sinceLabel="Time since last image"
      lastImage="2026-04-28T14:02:01"
    />,
  );
  expect(screen.getByText("71:59:59")).toBeDefined();
});

test("time-since clock switches to days and hours after three days", () => {
  // Last image 4d 5h 3m before now (08:58:37 TAI is 08:58:00 UTC) → 4d 5h.
  render(
    <LiveClocks
      sinceLabel="Time since last image"
      lastImage="2026-04-27T08:58:37"
    />,
  );
  expect(screen.getByText("4d 5h")).toBeDefined();
});

test("no time-since clock without a label", () => {
  render(<LiveClocks sinceLabel={null} lastImage="2026-05-01T13:57:35" />);
  expect(screen.queryByText(/time since/i)).toBeNull();
});

test("no time-since value when Date begin can't be parsed", () => {
  // A bare time with no date can't be anchored; only the UTC clock shows.
  render(<LiveClocks sinceLabel="Time since last image" lastImage="10:12:16" />);
  expect(screen.getByText("UTC")).toBeDefined();
  // The label only renders alongside a computed value.
  expect(screen.queryByText("Time since last image")).toBeNull();
});
