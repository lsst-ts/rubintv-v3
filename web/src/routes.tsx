import type { ReactElement } from "react";
import {
  Navigate,
  RouteObject,
  useLocation,
  useParams,
} from "react-router-dom";
import { Layout } from "./components/Layout";
import { RouteError } from "./components/RouteError";
import { RouteGuard } from "./components/RouteGuard";
import { Home } from "./views/Home";
import { Location } from "./views/Location";
import { CameraTable } from "./views/CameraTable";
import { Channel } from "./views/Channel";
import { ChannelBrowser } from "./views/ChannelBrowser";
import { NightReport } from "./views/NightReport";
import { AllSky } from "./views/AllSky";
import { Detectors } from "./views/Detectors";
import { Admin } from "./views/Admin";
import { Mosaic } from "./views/Mosaic";
import { Status } from "./views/Status";
import { Guide } from "./views/Guide";
import { NotFound } from "./views/NotFound";

// Every view on a route carrying a :location/:camera/:channel param is wrapped
// (the night-report redirect lands on one that is) so a URL naming something
// this deployment doesn't have renders the 404 page rather than a shell around
// missing data. Until the config resolves the guard shows a skeleton in the
// view's place, and mounts the view the moment it lands.
const guarded = (element: ReactElement) => (
  <RouteGuard>{element}</RouteGuard>
);

// The Nightly Summary's URL before it was renamed: links made then keep
// working, ?date= included. Done here rather than as a server redirect so it
// also works under the dev server, which never asks the backend for a page.
function NightReportRedirect() {
  const { location, camera } = useParams();
  const { search } = useLocation();
  return <Navigate to={`/${location}/${camera}/nightly-summary${search}`} replace />;
}

// Gives each view its own error page: what a view throws while rendering or
// in an effect is caught at its route and drawn where the view was, inside
// the Layout, so the header and navigation stay.
const caught = (views: RouteObject[]): RouteObject[] =>
  views.map((view) => ({ ...view, errorElement: <RouteError /> }));

// Path-based route table — each path fully describes a tab's state, so a
// deep link restores the exact view on hard reload (Decision 7). The backend
// serves a catch-all -> index.html in production (Phase 7) so these resolve.
// The router ranks a fixed segment above a parameter, whatever the order
// here, so "status" or "current" is never read as a location or a channel
// name; the config loader refuses a location, camera or channel that takes
// one of those words.
export const routes: RouteObject[] = [
  {
    path: "/",
    element: <Layout />,
    // Last resort, for a throw in the shell itself: nothing of the app is
    // left to draw, so this stands alone.
    errorElement: <RouteError whole />,
    children: caught([
      { index: true, element: <Home /> },
      // Site-wide views; their fixed path segments outrank :location, so
      // they aren't read as location names. Cluster status and admin control
      // readback are deployment-wide (their config lives at the top level,
      // not under a location), so they are not camera sub-pages.
      { path: "status", element: <Status /> },
      { path: "detectors", element: <Detectors /> },
      { path: "admin", element: <Admin /> },
      // Observing-block guide: deployment-wide, per ConsDB instrument.
      { path: "guide", element: <Guide /> },
      { path: "guide/:instrument", element: <Guide /> },
      { path: ":location", element: guarded(<Location />) },
      { path: ":location/:camera", element: guarded(<CameraTable />) },
      // The Channels tab: a browser of the camera's channels. The fixed
      // "channels" outranks :channel, so it isn't read as a channel name.
      { path: ":location/:camera/channels", element: guarded(<ChannelBrowser />) },
      { path: ":location/:camera/nightly-summary", element: guarded(<NightReport />) },
      { path: ":location/:camera/night-report", element: <NightReportRedirect /> },
      { path: ":location/:camera/allsky", element: guarded(<AllSky />) },
      { path: ":location/:camera/mosaic", element: guarded(<Mosaic />) },
      // Live "current" view: follows the latest image as new exposures arrive,
      // keeping the URL stable. Its fixed "current" suffix makes it a route
      // of its own, apart from the seq/date deep link.
      {
        path: ":location/:camera/:channel/current",
        element: guarded(<Channel live />),
      },
      { path: ":location/:camera/:channel", element: guarded(<Channel />) },
      // Anything deeper or otherwise unmatched (a stray path segment, a typo'd
      // system page) is a 404 — without this react-router renders the Layout
      // with an empty outlet, so a bad URL looked like a blank page. The
      // handle lets the Layout recognise it (it matches no :location param, so
      // there's nothing in useParams to tell it apart from Home) and drop the
      // status pills that have nothing to report on a 404.
      { path: "*", element: <NotFound />, handle: { notFound: true } },
    ]),
  },
];
