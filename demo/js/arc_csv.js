/**
 * Arc transaction CSV parser and tap pairer ported from app/arc_client.py and app/sync_service.py.
 * Uses timezone-independent wall-clock arithmetic so Edmonton timestamps never shift in visitors' browsers.
 */

const MONTHS = {
  jan: 1,
  feb: 2,
  mar: 3,
  apr: 4,
  may: 5,
  jun: 6,
  jul: 7,
  aug: 8,
  sep: 9,
  oct: 10,
  nov: 11,
  dec: 12,
};

const pad2 = (n) => String(n).padStart(2, "0");

/**
 * RFC-4180 compliant CSV row tokenizer handling UTF-8 BOM, quoted commas, escaped quotes, and CRLF/LF.
 */
export function parseCsvRows(rawText) {
  const text = String(rawText ?? "").replace(/^\uFEFF/, "");
  const rows = [];
  let row = [];
  let field = "";
  let inQuotes = false;

  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i++;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
      continue;
    }

    if (ch === '"') {
      inQuotes = true;
    } else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\r") {
      if (text[i + 1] === "\n") i++;
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
    } else if (ch === "\n") {
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
    } else {
      field += ch;
    }
  }

  if (field.length > 0 || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

/**
 * Parses an ISO local string "YYYY-MM-DDTHH:MM[:SS]" into wall-clock metadata.
 */
export function parseIsoLocal(isoStr) {
  const m = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/.exec(String(isoStr || "").trim());
  if (!m) return null;
  const year = Number(m[1]);
  const month = Number(m[2]);
  const day = Number(m[3]);
  const hour = Number(m[4]);
  const minute = Number(m[5]);
  const second = Number(m[6] || 0);
  const utcMs = Date.UTC(year, month - 1, day, hour, minute, second);
  const check = new Date(utcMs);
  if (
    check.getUTCFullYear() !== year ||
    check.getUTCMonth() !== month - 1 ||
    check.getUTCDate() !== day
  ) {
    return null;
  }
  // Python weekday: Monday=0 .. Sunday=6
  const weekday = (check.getUTCDay() + 6) % 7;
  const iso = `${String(year).padStart(4, "0")}-${pad2(month)}-${pad2(day)}T${pad2(hour)}:${pad2(minute)}:${pad2(second)}`;
  return {
    iso,
    dateIso: iso.slice(0, 10),
    year,
    month,
    day,
    hour,
    minute,
    second,
    weekday,
    epochSec: Math.floor(utcMs / 1000),
  };
}

export function addSecondsToIsoLocal(isoStr, deltaSeconds) {
  const parsed = parseIsoLocal(isoStr);
  if (!parsed) return null;
  const d = new Date((parsed.epochSec + Math.round(deltaSeconds)) * 1000);
  return (
    `${String(d.getUTCFullYear()).padStart(4, "0")}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())}` +
    `T${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}:${pad2(d.getUTCSeconds())}`
  );
}

/**
 * Parses Arc CSV Date ("Jan-15-2030") + Time ("08:45 AM") matching Python's "%b-%d-%Y %I:%M %p".
 */
export function parseArcDateTime(dateStr, timeStr) {
  const dm = /^([A-Za-z]{3})-(\d{1,2})-(\d{4})$/.exec(String(dateStr || "").trim());
  const tm = /^(\d{1,2}):(\d{2})\s*([AaPp][Mm])$/.exec(String(timeStr || "").trim());
  if (!dm || !tm) return null;

  const month = MONTHS[dm[1].toLowerCase()];
  const day = Number(dm[2]);
  const year = Number(dm[3]);
  let hour = Number(tm[1]);
  const minute = Number(tm[2]);
  const ampm = tm[3].toUpperCase();

  if (!month || day < 1 || day > 31 || hour < 1 || hour > 12 || minute < 0 || minute > 59) {
    return null;
  }
  if (ampm === "AM") {
    if (hour === 12) hour = 0;
  } else if (hour !== 12) {
    hour += 12;
  }

  return parseIsoLocal(
    `${String(year).padStart(4, "0")}-${pad2(month)}-${pad2(day)}T${pad2(hour)}:${pad2(minute)}:00`
  );
}

/**
 * Parses raw Arc CSV text into RawTap objects, newest first as Arc writes them.
 * Throws if a tap's date cannot be read. Leaving that tap out would pair the taps around it wrongly.
 * A tap without any date or time is skipped.
 */
export function parseArcCsvText(csvText) {
  const rows = parseCsvRows(csvText);
  const header = (rows[0] ?? []).map((h) => h.trim());
  const idxOf = (col) => header.findIndex((h) => h.toLowerCase() === col.toLowerCase());

  const iDate = idxOf("Date");
  const iTime = idxOf("Time");
  const iDesc = idxOf("Description");
  const iLoc = idxOf("Location");
  const iAgency = idxOf("Agency");
  const iService = idxOf("Service Type");

  if ([iDate, iTime, iDesc, iLoc].includes(-1)) {
    throw new Error(
      "This is not an Arc transaction export: it needs the columns Date, Time, Description and Location."
    );
  }

  const taps = [];
  for (let r = 1; r < rows.length; r++) {
    const row = rows[r];
    if (!row || row.every((cell) => !cell || !cell.trim())) continue;

    const description = (row[iDesc] || "").trim();
    const descLower = description.toLowerCase();
    let tapType = null;
    if (descLower.includes("missing")) {
      tapType = "missing";
    } else if (descLower.includes("entry")) {
      tapType = "entry";
    } else if (descLower.includes("exit")) {
      tapType = "exit";
    } else {
      continue;
    }

    const dateStr = (row[iDate] || "").trim();
    const timeStr = (row[iTime] || "").trim();
    if (!dateStr || !timeStr) continue;

    const dt = parseArcDateTime(dateStr, timeStr);
    if (!dt) {
      throw new Error(
        `Line ${r + 1}: cannot read the date "${dateStr} ${timeStr}". Import the file as myarc.ca ` +
          "gave it: saving it from a spreadsheet can change the dates."
      );
    }

    const serviceType = iService !== -1 ? (row[iService] || "").trim() : "";
    const location = (row[iLoc] || "").trim();
    const agency = iAgency !== -1 ? (row[iAgency] || "").trim() : "";

    taps.push({
      iso: dt.iso,
      dateIso: dt.dateIso,
      epochSec: dt.epochSec,
      hour: dt.hour,
      weekday: dt.weekday,
      location,
      serviceType,
      isLrt: serviceType === "ETS LRT",
      tapType,
      description,
      agency,
    });
  }

  // Standard myarc.ca exports are newest-first; if a visitor re-sorted oldest-first in Excel, normalize to newest-first.
  if (taps.length >= 2 && taps[0].epochSec < taps[taps.length - 1].epochSec) {
    taps.reverse();
  }

  return taps;
}

/**
 * Pairs reverse-chronological Arc taps into chronological (oldest-first) rides.
 * Preserves midnight-crossing trips naturally because each tap carries its own full date + time.
 */
export function pairTaps(taps) {
  const pairedRev = [];
  const warnings = [];
  let pendingExit = null;

  const fmtWarnTs = (iso) => iso.slice(0, 16).replace("T", " ");

  for (const tap of taps) {
    if (tap.tapType === "exit" || tap.tapType === "missing") {
      if (pendingExit !== null) {
        warnings.push(
          `Skipped unpaired exit tap at ${fmtWarnTs(pendingExit.iso)} (${pendingExit.location})`
        );
      }
      pendingExit = tap;
    } else if (tap.tapType === "entry") {
      if (pendingExit === null) {
        pairedRev.push({
          entry: tap,
          exit: null,
          isMissingFare: false,
          missingTap: null,
        });
        continue;
      }

      const exitTap = pendingExit;
      pendingExit = null;

      if (exitTap.tapType === "missing") {
        pairedRev.push({
          entry: tap,
          exit: null,
          isMissingFare: true,
          missingTap: exitTap,
        });
        continue;
      }

      pairedRev.push({
        entry: tap,
        exit: exitTap,
        isMissingFare: false,
        missingTap: null,
      });
    }
  }

  if (pendingExit !== null) {
    warnings.push(
      `Skipped unpaired exit tap at ${fmtWarnTs(pendingExit.iso)} (${pendingExit.location})`
    );
  }

  pairedRev.reverse();
  return { paired: pairedRev, warnings };
}
