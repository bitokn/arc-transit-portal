/* Words and colours that the portal and the phone widget write the same way. */
"use strict";

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

const plural = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;

function lengthText(seconds) {
  if (!(seconds > 0)) return "";
  const minutes = Math.max(1, Math.round(seconds / 60));
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (!hours) return `${minutes} min`;
  return rest ? `${hours} h ${rest} min` : `${hours} h`;
}

/* ETS gives every word of a destination a capital: "Kingsway Tc Via Nait". This is for reading
   only; a ride keeps the name it was saved with, so that its colour and history stay together. */

const SPELLINGS = {
  Am: "AM", Cmn: "Common", "Gov'T": "Gov't", He: "HE", Hs: "HS", Jj: "JJ", Macdonald: "MacDonald",
  Macewan: "MacEwan", Mccaffery: "McCaffery", Mcnally: "McNally", Mcqueen: "McQueen", Nait: "NAIT",
  Pm: "PM", Rah: "RAH", Sjt: "SJT", Tc: "TC", Wem: "WEM",
};
const SMALL_WORDS = new Set(["And", "At", "In", "Of", "The", "To", "Via"]);

function nameText(name) {
  return String(name || "")
    .replace(/^\| /, "")
    .replaceAll(" | ", ", ")
    .replace(/[A-Za-z']+/g, (word, at) => {
      if (at > 0 && SMALL_WORDS.has(word)) return word.toLowerCase();
      return Object.hasOwn(SPELLINGS, word) ? SPELLINGS[word] : word;
    });
}

/** Keeps the bay letter on the same line as the word "Bay". */
const stopText = (name) => String(name || "").replace(/ Bay (\w+)$/, " Bay\u00a0$1");

// The calendar engine names a ride without a route this way; the ride itself holds null.
const NO_ROUTE = "Unknown Route";
const NO_DIRECTION = "Unknown Dir";

const hasRoute = (r) => Boolean(r.route) && r.route !== NO_ROUTE;
const shortRoute = (route) => route.replace(/ Line$/, "");
const directionText = (r) => (r.direction && r.direction !== NO_DIRECTION ? nameText(r.direction) : "");

/** White where it reads well on the route colour (4.5:1 or better), otherwise black. */
function textOn(hex) {
  const n = parseInt(hex.slice(1), 16);
  const [r, g, b] = [n >> 16, (n >> 8) & 255, n & 255].map((v) => {
    const c = v / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05) >= 4.5 ? "#ffffff" : "#000000";
}
