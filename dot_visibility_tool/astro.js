/**
 * astro.js - Astronomical Calculation Engine for DOT Devasthal Visibility Tool
 * 
 * Implements high-precision algorithms based on Jean Meeus "Astronomical Algorithms"
 * Tailored for 3.6m Devasthal Optical Telescope (ARIES, Nainital, India)
 */

const DOT_OBSERVATORY = {
  name: "3.6m Devasthal Optical Telescope (DOT), ARIES",
  lat: 29.3608,       // 29° 21' 39" N
  lon: 79.6844,       // 79° 41' 04" E
  elevation: 2424,    // meters
  timezone: 5.5,      // IST (UTC + 5.5)
  limits: {
    lowerDefault: 15.0,  // degrees
    lowerMin: 5.0,
    upperZenith: 87.5   // zenith blind-spot cone limit
  }
};

const RAD = Math.PI / 180.0;
const DEG = 180.0 / Math.PI;

/**
 * Coordinate Parsing: handles sexagesimal (hh mm ss / dd mm ss) & decimal formats
 */
function parseRA(input) {
  if (input === null || input === undefined) return { valid: false, error: "Empty RA" };
  const str = input.toString().trim();
  if (!str) return { valid: false, error: "Empty RA" };

  // Match decimal: e.g. 26.7715 or 1.7847h
  if (/^[+-]?\d+(\.\d+)?\s*(h|hrs?|deg|°)?$/i.test(str)) {
    let val = parseFloat(str);
    if (/h|hrs?/i.test(str)) {
      // Explicitly hours
      val = val * 15.0;
    } else if (!/deg|°/i.test(str) && val <= 24.0) {
      // Standard astronomical convention: if <= 24 without unit, usually hours
      val = val * 15.0;
    }
    val = ((val % 360) + 360) % 360;
    return { valid: true, deg: val, hours: val / 15.0 };
  }

  // Sexagesimal formats: "01 47 05.17", "01:47:05.17", "01h 47m 05.17s", "01h47m05.17s"
  const tokens = str.split(/[\s:hmsHMS]+/).filter(t => t.length > 0);
  if (tokens.length >= 1) {
    const h = parseFloat(tokens[0]);
    const m = tokens.length > 1 ? parseFloat(tokens[1]) : 0;
    const s = tokens.length > 2 ? parseFloat(tokens[2]) : 0;
    
    if (isNaN(h) || isNaN(m) || isNaN(s)) {
      return { valid: false, error: "Invalid RA numbers" };
    }
    const hours = h + m / 60.0 + s / 3600.0;
    const deg = ((hours * 15.0 % 360) + 360) % 360;
    return { valid: true, deg: deg, hours: deg / 15.0 };
  }

  return { valid: false, error: "Cannot parse RA format" };
}

function parseDec(input) {
  if (input === null || input === undefined) return { valid: false, error: "Empty Dec" };
  const str = input.toString().trim();
  if (!str) return { valid: false, error: "Empty Dec" };

  const isNeg = str.startsWith("-");

  // Match decimal: e.g. +61.2586 or -12.5 or 61.2586
  if (/^[+-]?\d+(\.\d+)?\s*(deg|°)?$/i.test(str)) {
    const val = parseFloat(str);
    if (isNaN(val) || val < -90 || val > 90) {
      return { valid: false, error: "Dec must be between -90° and +90°" };
    }
    return { valid: true, deg: val };
  }

  // Sexagesimal: "+61 15 30.8", "61:15:30.8", "+61d 15m 30.8s", "-23:45:12"
  const cleanStr = str.replace(/^[+-]/, "");
  const tokens = cleanStr.split(/[\s:dmsDMS°'"]+/).filter(t => t.length > 0);
  if (tokens.length >= 1) {
    const d = parseFloat(tokens[0]);
    const m = tokens.length > 1 ? parseFloat(tokens[1]) : 0;
    const s = tokens.length > 2 ? parseFloat(tokens[2]) : 0;
    
    if (isNaN(d) || isNaN(m) || isNaN(s)) {
      return { valid: false, error: "Invalid Dec numbers" };
    }
    let deg = d + m / 60.0 + s / 3600.0;
    if (isNeg) deg = -deg;
    if (deg < -90 || deg > 90) {
      return { valid: false, error: "Dec must be between -90° and +90°" };
    }
    return { valid: true, deg: deg };
  }

  return { valid: false, error: "Cannot parse Dec format" };
}

function degToHms(deg, sep = " ") {
  const totalHours = ((deg % 360) + 360) % 360 / 15.0;
  const h = Math.floor(totalHours);
  const m = Math.floor((totalHours - h) * 60.0);
  const s = ((totalHours - h) * 60.0 - m) * 60.0;
  
  const pad = (n, len = 2) => String(n).padStart(len, "0");
  const sStr = s.toFixed(2).padStart(5, "0");
  
  if (sep === ":") return `${pad(h)}:${pad(m)}:${sStr}`;
  if (sep === "hms") return `${pad(h)}h ${pad(m)}m ${sStr}s`;
  return `${pad(h)} ${pad(m)} ${sStr}`;
}

function degToDms(deg, sep = " ") {
  const sign = deg < 0 ? "-" : "+";
  const abs = Math.abs(deg);
  const d = Math.floor(abs);
  const m = Math.floor((abs - d) * 60.0);
  const s = ((abs - d) * 60.0 - m) * 60.0;
  
  const pad = (n, len = 2) => String(n).padStart(len, "0");
  const sStr = s.toFixed(1).padStart(4, "0");
  
  if (sep === ":") return `${sign}${pad(d)}:${pad(m)}:${sStr}`;
  if (sep === "dms") return `${sign}${pad(d)}° ${pad(m)}' ${sStr}"`;
  return `${sign}${pad(d)} ${pad(m)} ${sStr}`;
}

/**
 * Julian Date calculation from Calendar Date and UT hours
 */
function getJulianDay(year, month, day, utHours = 0) {
  let y = year;
  let m = month;
  if (m <= 2) {
    y -= 1;
    m += 12;
  }
  const A = Math.floor(y / 100);
  const B = 2 - A + Math.floor(A / 4);
  const jd = Math.floor(365.25 * (y + 4716)) + Math.floor(30.6001 * (m + 1)) + day + B - 1524.5 + utHours / 24.0;
  return jd;
}

/**
 * Greenwich Mean Sidereal Time in degrees
 */
function getGMST(jd) {
  const T = (jd - 2451545.0) / 36525.0;
  let theta0 = 280.46061837 + 360.98564736629 * (jd - 2451545.0) + 0.000387933 * T * T - (T * T * T) / 38710000.0;
  return ((theta0 % 360.0) + 360.0) % 360.0;
}

/**
 * Local Sidereal Time in degrees
 */
function getLST(jd, lonDeg) {
  return ((getGMST(jd) + lonDeg) % 360.0 + 360.0) % 360.0;
}

/**
 * Convert RA, Dec to Altitude and Azimuth (0° = North, 90° = East, 180° = South, 270° = West)
 */
function raDecToAltAz(raDeg, decDeg, lstDeg, latDeg) {
  let haDeg = (lstDeg - raDeg) % 360.0;
  if (haDeg > 180.0) haDeg -= 360.0;
  if (haDeg < -180.0) haDeg += 360.0;

  const ha = haDeg * RAD;
  const dec = decDeg * RAD;
  const lat = latDeg * RAD;

  const sinAlt = Math.sin(dec) * Math.sin(lat) + Math.cos(dec) * Math.cos(lat) * Math.cos(ha);
  const alt = Math.asin(Math.max(-1.0, Math.min(1.0, sinAlt)));

  const cosAz = (Math.sin(dec) - Math.sin(alt) * Math.sin(lat)) / (Math.cos(alt) * Math.cos(lat) + 1e-12);
  const sinAz = -Math.cos(dec) * Math.sin(ha) / (Math.cos(alt) + 1e-12);
  let az = Math.atan2(sinAz, cosAz);
  let azDeg = ((az * DEG) % 360.0 + 360.0) % 360.0;

  return { alt: alt * DEG, az: azDeg, ha: haDeg };
}

/**
 * Atmospheric Airmass using Kasten & Young (1989) formula
 */
function getAirmass(altDeg) {
  if (altDeg <= 0) return 99.0;
  const z = 90.0 - altDeg;
  // Kasten & Young 1989
  const denom = Math.cos(z * RAD) + 0.50572 * Math.pow(6.07995 + (90.0 - z), -1.6364);
  const airmass = 1.0 / denom;
  return airmass > 0 && airmass < 50 ? airmass : (altDeg < 1.0 ? 50.0 : airmass);
}

/**
 * Solar position (Jean Meeus algorithm, ~0.01 deg accuracy)
 */
function getSunCoords(jd) {
  const d = jd - 2451545.0;
  const g = ((357.529 + 0.98560028 * d) % 360.0 + 360.0) % 360.0;
  const q = ((280.459 + 0.98564736 * d) % 360.0 + 360.0) % 360.0;
  const L = ((q + 1.915 * Math.sin(g * RAD) + 0.020 * Math.sin(2 * g * RAD)) % 360.0 + 360.0) % 360.0;
  const e = 23.439 - 0.00000036 * d;

  const sinDec = Math.sin(e * RAD) * Math.sin(L * RAD);
  const decDeg = Math.asin(sinDec) * DEG;

  const y = Math.cos(e * RAD) * Math.sin(L * RAD);
  const x = Math.cos(L * RAD);
  const raDeg = ((Math.atan2(y, x) * DEG) % 360.0 + 360.0) % 360.0;

  return { ra: raDeg, dec: decDeg };
}

/**
 * Lunar position & phase (Meeus simplified lunar ephemeris)
 */
function getMoonCoords(jd) {
  const T = (jd - 2451545.0) / 36525.0;
  const L_prime = 218.3164477 + 481267.88123421 * T;
  const D = 297.8501921 + 445267.1114034 * T;
  const M = 357.5291092 + 35999.0502909 * T;
  const M_prime = 134.9633964 + 477198.8675055 * T;
  const F = 93.2720950 + 483202.0175233 * T;

  const lRad = (L_prime + 6.289 * Math.sin(M_prime * RAD)
                        - 1.274 * Math.sin((2 * D - M_prime) * RAD)
                        + 0.658 * Math.sin(2 * D * RAD)
                        + 0.214 * Math.sin(2 * M_prime * RAD)
                        - 0.186 * Math.sin(M * RAD)
                        - 0.114 * Math.sin(2 * F * RAD)) * RAD;

  const bRad = (5.128 * Math.sin(F * RAD)
              + 0.281 * Math.sin((M_prime + F) * RAD)
              + 0.277 * Math.sin((M_prime - F) * RAD)
              + 0.173 * Math.sin((2 * D - F) * RAD)) * RAD;

  const epsRad = (23.439291 - 0.0130042 * T) * RAD;

  const sinDec = Math.sin(bRad) * Math.cos(epsRad) + Math.cos(bRad) * Math.sin(epsRad) * Math.sin(lRad);
  const decDeg = Math.asin(sinDec) * DEG;

  const y = Math.sin(lRad) * Math.cos(epsRad) - Math.tan(bRad) * Math.sin(epsRad);
  const x = Math.cos(lRad);
  const raDeg = ((Math.atan2(y, x) * DEG) % 360.0 + 360.0) % 360.0;

  // Phase & illuminated fraction
  const dMod = ((D % 360.0) + 360.0) % 360.0;
  const illumFraction = (1.0 - Math.cos(dMod * RAD)) / 2.0;

  // Phase naming
  let phaseName = "New Moon";
  if (dMod >= 10 && dMod < 80) phaseName = "Waxing Crescent";
  else if (dMod >= 80 && dMod < 100) phaseName = "First Quarter";
  else if (dMod >= 100 && dMod < 170) phaseName = "Waxing Gibbous";
  else if (dMod >= 170 && dMod < 190) phaseName = "Full Moon";
  else if (dMod >= 190 && dMod < 260) phaseName = "Waning Gibbous";
  else if (dMod >= 260 && dMod < 280) phaseName = "Last Quarter";
  else if (dMod >= 280 && dMod < 350) phaseName = "Waning Crescent";

  return {
    ra: raDeg,
    dec: decDeg,
    phaseAngle: dMod,
    illumFraction: illumFraction,
    phaseName: phaseName
  };
}

/**
 * Angular separation between two celestial points (degrees)
 */
function getAngularSeparation(ra1Deg, dec1Deg, ra2Deg, dec2Deg) {
  const r1 = ra1Deg * RAD;
  const d1 = dec1Deg * RAD;
  const r2 = ra2Deg * RAD;
  const d2 = dec2Deg * RAD;
  const cosDist = Math.sin(d1) * Math.sin(d2) + Math.cos(d1) * Math.cos(d2) * Math.cos(r1 - r2);
  const dist = Math.acos(Math.max(-1.0, Math.min(1.0, cosDist)));
  return dist * DEG;
}

/**
 * Calculate complete 24h ephemeris & visibility profile for DOT Devasthal
 * dateStr: YYYY-MM-DD
 * target: { ra: deg, dec: deg, name: string }
 * options: { tzOffset: 5.5, lowerLimit: 15.0, upperLimit: 87.5 }
 */
function computeVisibilityTimeline(dateStr, target, options = {}) {
  const tz = options.tzOffset !== undefined ? options.tzOffset : DOT_OBSERVATORY.timezone;
  const lat = DOT_OBSERVATORY.lat;
  const lon = DOT_OBSERVATORY.lon;
  const lowerLimit = options.lowerLimit !== undefined ? options.lowerLimit : DOT_OBSERVATORY.limits.lowerDefault;
  const upperLimit = options.upperLimit !== undefined ? options.upperLimit : DOT_OBSERVATORY.limits.upperZenith;
  const maxDec = options.maxDec !== undefined ? options.maxDec : null;
  const withinDec = maxDec === null || target.dec <= maxDec;

  const parts = dateStr.split("-").map(p => parseInt(p, 10));
  const year = parts[0];
  const month = parts[1];
  const day = parts[2];

  // We sample 24 hours of Local Time from 00:00 to 24:00 (step = 5 mins -> 289 points)
  const steps = 288;
  const timeline = [];
  let transitPoint = { alt: -99, timeHours: 0, index: 0, airmass: 99 };
  let darkHoursObservable = 0;
  const dtHours = 24.0 / steps;

  // Find twilight events
  // Sun altitudes:
  // -0.833° : Sunrise / Sunset
  // -6°     : Civil twilight
  // -12°    : Nautical twilight
  // -18°    : Astronomical twilight
  const events = {
    sunset: null,
    sunrise: null,
    civilDusk: null,
    civilDawn: null,
    nauticalDusk: null,
    nauticalDawn: null,
    astroDusk: null,
    astroDawn: null
  };

  let prevSunAlt = null;

  for (let i = 0; i <= steps; i++) {
    const localHour = i * dtHours;
    const utHour = localHour - tz;
    const jd = getJulianDay(year, month, day, utHour);
    const lst = getLST(jd, lon);

    // Target Alt/Az
    const targetCoord = raDecToAltAz(target.ra, target.dec, lst, lat);
    const targetAirmass = getAirmass(targetCoord.alt);

    // Sun Alt/Az
    const sun = getSunCoords(jd);
    const sunCoord = raDecToAltAz(sun.ra, sun.dec, lst, lat);

    // Moon Alt/Az & Phase
    const moon = getMoonCoords(jd);
    const moonCoord = raDecToAltAz(moon.ra, moon.dec, lst, lat);
    const moonSep = getAngularSeparation(target.ra, target.dec, moon.ra, moon.dec);

    if (targetCoord.alt > transitPoint.alt) {
      transitPoint = {
        alt: targetCoord.alt,
        timeHours: localHour,
        index: i,
        airmass: targetAirmass,
        az: targetCoord.az,
        moonSep: moonSep
      };
    }

    // Is it observable during astronomical night?
    const isDarkNight = sunCoord.alt <= -18.0;
    const isAboveLimit = withinDec && targetCoord.alt >= lowerLimit && targetCoord.alt <= upperLimit;
    if (isDarkNight && isAboveLimit) {
      darkHoursObservable += dtHours;
    }

    // Event detection across intervals
    if (prevSunAlt !== null) {
      checkEventCross(prevSunAlt, sunCoord.alt, -0.833, localHour - dtHours, localHour, (h, isSetting) => {
        if (isSetting) events.sunset = h; else events.sunrise = h;
      });
      checkEventCross(prevSunAlt, sunCoord.alt, -6.0, localHour - dtHours, localHour, (h, isSetting) => {
        if (isSetting) events.civilDusk = h; else events.civilDawn = h;
      });
      checkEventCross(prevSunAlt, sunCoord.alt, -12.0, localHour - dtHours, localHour, (h, isSetting) => {
        if (isSetting) events.nauticalDusk = h; else events.nauticalDawn = h;
      });
      checkEventCross(prevSunAlt, sunCoord.alt, -18.0, localHour - dtHours, localHour, (h, isSetting) => {
        if (isSetting) events.astroDusk = h; else events.astroDawn = h;
      });
    }
    prevSunAlt = sunCoord.alt;

    timeline.push({
      localHour: localHour,
      utHour: (utHour + 24) % 24,
      jd: jd,
      lst: lst,
      targetAlt: targetCoord.alt,
      targetAz: targetCoord.az,
      targetAirmass: targetAirmass,
      sunAlt: sunCoord.alt,
      moonAlt: moonCoord.alt,
      moonSep: moonSep,
      moonPhase: moon.illumFraction,
      moonPhaseName: moon.phaseName,
      isDarkNight: isDarkNight,
      isObservable: isAboveLimit && isDarkNight
    });
  }

  return {
    timeline: timeline,
    events: events,
    transit: transitPoint,
    darkHoursObservable: darkHoursObservable,
    lowerLimit: lowerLimit,
    upperLimit: upperLimit,
    maxDec: maxDec,
    withinDec: withinDec,
    target: target,
    date: dateStr,
    timezone: tz
  };
}

function checkEventCross(alt1, alt2, threshold, t1, t2, callback) {
  if ((alt1 >= threshold && alt2 < threshold)) {
    // Setting
    const frac = (threshold - alt1) / (alt2 - alt1 + 1e-12);
    callback(t1 + frac * (t2 - t1), true);
  } else if ((alt1 < threshold && alt2 >= threshold)) {
    // Rising
    const frac = (threshold - alt1) / (alt2 - alt1 + 1e-12);
    callback(t1 + frac * (t2 - t1), false);
  }
}

/**
 * Prominent Constellations & Bright Stars catalog for local Sky Radar projection
 */
const SKY_CONSTELLATIONS = [
  {
    name: "Ursa Major (Big Dipper)",
    lines: [
      [[165.93, 61.75], [165.46, 56.38]], // Dubhe - Merak
      [[165.46, 56.38], [178.46, 53.69]], // Merak - Phecda
      [[178.46, 53.69], [183.86, 57.03]], // Phecda - Megrez
      [[183.86, 57.03], [165.93, 61.75]], // Megrez - Dubhe
      [[183.86, 57.03], [193.51, 55.96]], // Megrez - Alioth
      [[193.51, 55.96], [200.98, 54.92]], // Alioth - Mizar
      [[200.98, 54.92], [206.88, 49.31]]  // Mizar - Alkaid
    ]
  },
  {
    name: "Cassiopeia",
    lines: [
      [[9.83, 59.15], [10.13, 56.54]],   // Caph - Schedar
      [[10.13, 56.54], [14.18, 60.72]],  // Schedar - Gamma Cas
      [[14.18, 60.72], [21.45, 60.24]],  // Gamma Cas - Ruchbah
      [[21.45, 60.24], [28.60, 63.67]]   // Ruchbah - Segin
    ]
  },
  {
    name: "Orion",
    lines: [
      [[88.79, 7.41], [84.05, -1.20]],   // Betelgeuse - Alnitak
      [[78.63, 8.51], [83.00, -0.30]],   // Bellatrix - Mintaka
      [[83.00, -0.30], [83.52, -0.76]],  // Mintaka - Alnilam
      [[83.52, -0.76], [84.05, -1.20]],  // Alnilam - Alnitak
      [[84.05, -1.20], [86.94, -9.67]],  // Alnitak - Saiph
      [[83.00, -0.30], [78.42, -8.20]],  // Mintaka - Rigel
      [[78.63, 8.51], [88.79, 7.41]]    // Bellatrix - Betelgeuse
    ]
  },
  {
    name: "Cygnus (Northern Cross)",
    lines: [
      [[310.36, 45.28], [305.56, 40.26]], // Deneb - Sadr
      [[305.56, 40.26], [294.99, 27.96]], // Sadr - Albireo
      [[297.70, 45.13], [305.56, 40.26]], // Gienah - Sadr
      [[305.56, 40.26], [313.37, 34.37]]  // Sadr - Delta Cyg
    ]
  },
  {
    name: "Taurus",
    lines: [
      [[68.98, 16.51], [84.41, 28.61]],   // Aldebaran - Elnath
      [[68.98, 16.51], [83.78, 21.14]],   // Aldebaran - Zeta Tau
      [[68.98, 16.51], [63.63, 15.63]]    // Aldebaran - Gamma Tau
    ]
  },
  {
    name: "Leo",
    lines: [
      [[152.09, 11.97], [155.54, 15.43]], // Regulus - Algieba
      [[155.54, 15.43], [168.53, 20.52]], // Algieba - Zosma
      [[168.53, 20.52], [177.26, 14.57]], // Zosma - Denebola
      [[177.26, 14.57], [168.23, 13.19]], // Denebola - Chertan
      [[168.23, 13.19], [152.09, 11.97]]  // Chertan - Regulus
    ]
  }
];

const BRIGHT_STARS = [
  { name: "Polaris", ra: 37.95, dec: 89.26, mag: 1.98 },
  { name: "Vega", ra: 279.23, dec: 38.78, mag: 0.03 },
  { name: "Sirius", ra: 101.29, dec: -16.72, mag: -1.46 },
  { name: "Arcturus", ra: 213.92, dec: 19.18, mag: -0.05 },
  { name: "Capella", ra: 79.17, dec: 45.99, mag: 0.08 },
  { name: "Rigel", ra: 78.63, dec: -8.20, mag: 0.13 },
  { name: "Procyon", ra: 114.83, dec: 5.22, mag: 0.38 },
  { name: "Betelgeuse", ra: 88.79, dec: 7.41, mag: 0.50 },
  { name: "Altair", ra: 297.70, dec: 8.87, mag: 0.77 },
  { name: "Aldebaran", ra: 68.98, dec: 16.51, mag: 0.85 },
  { name: "Spica", ra: 201.30, dec: -11.16, mag: 0.98 },
  { name: "Antares", ra: 247.35, dec: -26.43, mag: 1.06 },
  { name: "Pollux", ra: 116.33, dec: 28.03, mag: 1.14 },
  { name: "Fomalhaut", ra: 344.41, dec: -29.62, mag: 1.17 },
  { name: "Deneb", ra: 310.36, dec: 45.28, mag: 1.25 },
  { name: "Regulus", ra: 152.09, dec: 11.97, mag: 1.36 }
];

// Export to window or module
if (typeof window !== "undefined") {
  window.DOT_OBSERVATORY = DOT_OBSERVATORY;
  window.parseRA = parseRA;
  window.parseDec = parseDec;
  window.degToHms = degToHms;
  window.degToDms = degToDms;
  window.getJulianDay = getJulianDay;
  window.getGMST = getGMST;
  window.getLST = getLST;
  window.raDecToAltAz = raDecToAltAz;
  window.getAirmass = getAirmass;
  window.getSunCoords = getSunCoords;
  window.getMoonCoords = getMoonCoords;
  window.getAngularSeparation = getAngularSeparation;
  window.computeVisibilityTimeline = computeVisibilityTimeline;
  window.SKY_CONSTELLATIONS = SKY_CONSTELLATIONS;
  window.BRIGHT_STARS = BRIGHT_STARS;
}
