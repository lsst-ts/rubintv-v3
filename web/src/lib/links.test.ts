import { afterEach, beforeEach, describe, expect, test } from "vitest";
import {
  fillTemplate,
  hasImageViewer,
  instanceEnv,
  keepHeaderless,
  processingBanner,
} from "./links";

describe("fillTemplate", () => {
  test("fills dayObs (hyphens stripped) and zero-padded seqNum", () => {
    const out = fillTemplate(
      "http://ccs.lsst.org/view?image=AT_O_{dayObs}_{seqNum:06}",
      "2026-04-10",
      252,
    );
    expect(out).toBe("http://ccs.lsst.org/view?image=AT_O_20260410_000252");
  });

  test("uses the controller default when no controller metadata is given", () => {
    const out = fillTemplate(
      "x_{controller:default=O}_{seqNum:06}",
      "2026-04-10",
      7,
    );
    expect(out).toBe("x_O_000007");
  });

  test("prefers the row's controller value over the default", () => {
    const out = fillTemplate(
      "x_{controller:default=O}_{seqNum:06}",
      "2026-04-10",
      7,
      { controller: "C" },
    );
    expect(out).toBe("x_C_000007");
  });

  test("maps siteLoc summit→cp and base→ls; unknown→empty", () => {
    const tmpl = "http://lsstcam-mcm.{siteLoc}.lsst.org/{seqNum:06}";
    expect(fillTemplate(tmpl, "2026-04-10", 1, { siteLocation: "summit" })).toBe(
      "http://lsstcam-mcm.cp.lsst.org/000001",
    );
    expect(fillTemplate(tmpl, "2026-04-10", 1, { siteLocation: "base" })).toBe(
      "http://lsstcam-mcm.ls.lsst.org/000001",
    );
    expect(fillTemplate(tmpl, "2026-04-10", 1, { siteLocation: "usdf" })).toBe(
      "http://lsstcam-mcm..lsst.org/000001",
    );
  });

  test("dev placeholder becomes -dev only on a dev instance", () => {
    const tmpl = "https://usdf-rsp{dev}.slac.stanford.edu/{seqNum:05}";
    expect(fillTemplate(tmpl, "2026-04-10", 42, { isDevInstance: true })).toBe(
      "https://usdf-rsp-dev.slac.stanford.edu/00042",
    );
    expect(fillTemplate(tmpl, "2026-04-10", 42, { isDevInstance: false })).toBe(
      "https://usdf-rsp.slac.stanford.edu/00042",
    );
  });

  test("fills a copy_row_template dataId string with a plain seq", () => {
    // Pasted as Python, where a zero-padded 000252 is a syntax error.
    const out = fillTemplate(
      'dataId = {"day_obs": {dayObs}, "seq_num": {seqNum}, "detector": 0}',
      "2026-04-10",
      252,
    );
    expect(out).toBe(
      'dataId = {"day_obs": 20260410, "seq_num": 252, "detector": 0}',
    );
  });

  test("fills the padded and the plain seq in one template", () => {
    expect(fillTemplate("{seqNum:06} is {seqNum}", "2026-04-10", "7")).toBe(
      "000007 is 7",
    );
  });
});

describe("hasImageViewer", () => {
  test("is true at summit/base only — the sites the viewer host resolves on", () => {
    expect(hasImageViewer("summit")).toBe(true);
    expect(hasImageViewer("base")).toBe(true);
    const away = ["usdf", "summit-usdf", "base-usdf", "tucson", "test", "local", ""];
    for (const loc of away) {
      expect(hasImageViewer(loc)).toBe(false);
    }
  });
});

describe("processingBanner", () => {
  test("USDF's LSSTCam cameras show the nightly-validation banner", () => {
    expect(processingBanner("usdf", "lsstcam")).toBe(
      "USDF Nightly Validation Processing",
    );
    expect(processingBanner("usdf", "lsstcam_aos")).toBe(
      "USDF Nightly Validation Processing",
    );
  });

  test("summit (and its USDF mirror) show the quicklook banner", () => {
    expect(processingBanner("summit", "lsstcam")).toBe(
      "Summit Quicklook Processing",
    );
    expect(processingBanner("summit-usdf", "lsstcam_aos")).toBe(
      "Summit Quicklook Processing",
    );
  });

  test("no banner for other cameras on a banner location", () => {
    expect(processingBanner("usdf", "auxtel")).toBeNull();
    expect(processingBanner("summit", "lsstcam_guider")).toBeNull();
  });

  test("no banner for the LSSTCam cameras on a non-banner location", () => {
    expect(processingBanner("base-usdf", "lsstcam")).toBeNull();
    expect(processingBanner("tucson-usdf", "lsstcam_aos")).toBeNull();
  });
});

describe("instanceEnv", () => {
  // jsdom's default location is http://localhost/, so the hostname branch
  // resolves to "localhost" when no non-prod site or declared env applies.
  test("a non-prod backend site wins over the hostname", () => {
    expect(instanceEnv("gha")).toBe("ci");
    expect(instanceEnv("test")).toBe("test");
    expect(instanceEnv("local")).toBe("localhost");
  });

  test("a deployment declared dev is dev on a prod-shaped site", () => {
    // Summit dev: site "summit", same host as prod — only the declaration
    // (RUBINTV_INSTANCE_ENV, via the index.html block) can tell.
    expect(instanceEnv("summit", { env: "dev" })).toBe("dev");
    expect(instanceEnv(undefined, { env: "dev" })).toBe("dev");
    // The non-deployment sites still name themselves.
    expect(instanceEnv("test", { env: "dev" })).toBe("test");
  });

  test("a deployment declared prod is not dev", () => {
    // Only the localhost check (jsdom) remains to flag it.
    expect(instanceEnv("summit", { env: "prod" })).toBe("localhost");
  });

  test("a prod site falls back to the hostname heuristic", () => {
    // usdf-k8s is prod, but the test host is localhost — still flagged.
    expect(instanceEnv("usdf-k8s")).toBe("localhost");
    expect(instanceEnv("summit")).toBe("localhost");
  });

  test("no site uses the hostname heuristic", () => {
    expect(instanceEnv()).toBe("localhost");
  });
});

describe("instanceEnv off localhost", () => {
  const real = window.location;
  beforeEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...real, hostname: "usdf-rsp.slac.stanford.edu" },
    });
  });
  afterEach(() => {
    Object.defineProperty(window, "location", { configurable: true, value: real });
  });

  test("a real deployment on a prod site is prod", () => {
    expect(instanceEnv("usdf-k8s", { env: "prod" })).toBe("prod");
    expect(instanceEnv()).toBe("prod");
    // Still dev when the deployment says so.
    expect(instanceEnv("summit", { env: "dev" })).toBe("dev");
  });
});

describe("keepHeaderless", () => {
  const embedded = new URLSearchParams("date=2026-04-10&headerless=true");

  test("an embedded view's links carry the parameter on", () => {
    expect(keepHeaderless("/local/auxtel/monitor/current", embedded)).toBe(
      "/local/auxtel/monitor/current?headerless=true",
    );
    expect(keepHeaderless("/local/auxtel/monitor?seq=7", embedded)).toBe(
      "/local/auxtel/monitor?seq=7&headerless=true",
    );
  });

  test("links in the full app are left as they are", () => {
    expect(keepHeaderless("/local/auxtel?date=x", new URLSearchParams())).toBe(
      "/local/auxtel?date=x",
    );
    // Only "true" turns the shell off (see Layout).
    const off = new URLSearchParams("headerless=false");
    expect(keepHeaderless("/local/auxtel", off)).toBe("/local/auxtel");
  });
});
