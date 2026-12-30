import { useLocation, useNavigate } from "react-router-dom";

/** The address and its state, for a test to read. */
export function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search + JSON.stringify(location.state ?? null)}</output>;
}

/** A way off the page under test. */
export function Elsewhere() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate("/elsewhere")}>
      go elsewhere
    </button>
  );
}
