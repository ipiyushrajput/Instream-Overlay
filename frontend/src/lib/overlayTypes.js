// How each overlay type looks, as a tiny diagram of where the art goes on a 16:9 frame.
// The server owns the type list (/api/overlay-types); this only adds the picture.
export const TYPE_DIAGRAM = {
  lband: [{ left: 0, top: 0, width: "24%", height: "100%" }, { left: 0, bottom: 0, width: "100%", height: "28%" }],
  top_band: [{ top: 0, left: 0, right: 0, height: "14%" }],
  bottom_band: [{ bottom: 0, left: 0, right: 0, height: "22%" }],
  pip: [{ inset: 0, opacity: 0.35 }],
  logo: [{ top: "8%", right: "6%", width: "16%", height: "12%" }],
  rband: [{ right: 0, top: 0, width: "24%", height: "100%" }, { left: 0, bottom: 0, width: "100%", height: "28%" }],
  double_box: [{ inset: 0, opacity: 0.35 }, { right: "4%", top: "19%", width: "29%", height: "62%" }],
  lower_third: [{ left: "5%", bottom: "9%", width: "46%", height: "12%" }],
  ticker: [{ left: 0, right: 0, bottom: 0, height: "8%" }],
  clock: [{ top: "6%", left: "4%", width: "18%", height: "9%", borderRadius: 999 }],
  qr: [{ bottom: "6%", right: "5%", width: "14%", height: "24%" }],
};

// Where the video ends up (the dark box), for the squeeze layouts.
export const TYPE_POCKET = {
  lband: { left: "24%", top: 0, right: 0, bottom: "28%" },
  top_band: { left: 0, top: "14%", right: 0, bottom: 0 },
  bottom_band: { left: 0, top: 0, right: 0, bottom: "22%" },
  pip: { left: "53%", top: "29%", width: "42%", height: "42%" },
  logo: { inset: 0 },
  rband: { left: 0, top: 0, right: "24%", bottom: "28%" },
  double_box: { left: "3%", top: "19%", width: "61%", height: "62%" },
  lower_third: { inset: 0 },
  ticker: { inset: 0 },
  clock: { inset: 0 },
  qr: { inset: 0 },
};

export const LOGO_CORNERS = [
  { value: "top_right", label: "Top right" },
  { value: "top_left", label: "Top left" },
  { value: "bottom_right", label: "Bottom right" },
  { value: "bottom_left", label: "Bottom left" },
];

export const typeLabel = (types, key) =>
  types.find((t) => t.key === key)?.label || String(key || "").replace(/_/g, " ");
