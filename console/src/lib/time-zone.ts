/**
 * 控制台统一按 Asia/Shanghai 显示时间与计日（用户定的口径）。
 *
 * 浏览器和本机系统时区可能不是东八区（本机系统时区就是美国太平洋时区），
 * 直接用 `toLocaleString()` 会让同一页上"接口给的上海时间"和"前端自己格式化的本地时间"差 16 小时。
 * 所有面向用户的时间都走这里；需要自定义格式时用 `epLocaleString`，不要直接调 `Date#toLocale*String`。
 */
export const EP_TIME_ZONE = "Asia/Shanghai";

type DateInput = string | number | Date | null | undefined;

export function toEpDate(value: DateInput): Date | null {
  if (value == null || value === "") return null;
  // 没带时区的 ISO 串按 UTC 理解（接口约定；浏览器默认会把它当成本地时间，在非东八区会错位）。
  const raw = typeof value === "string" && /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(value.trim()) ? `${value.trim().replace(" ", "T")}Z` : value;
  const date = raw instanceof Date ? raw : new Date(raw);
  return Number.isNaN(date.getTime()) ? null : date;
}

const numeric = new Intl.DateTimeFormat("en-CA", {
  timeZone: EP_TIME_ZONE, year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

function parts(date: Date) {
  const out: Record<string, string> = {};
  for (const part of numeric.formatToParts(date)) out[part.type] = part.value;
  // 个别运行时把午夜写成 24:00，统一回 00。
  if (out.hour === "24") out.hour = "00";
  return out as { year: string; month: string; day: string; hour: string; minute: string; second: string };
}

/** `YYYY-MM-DD`（上海日历日）。解析不了返回 null。 */
export function epDateKey(value: DateInput = new Date()): string | null {
  const date = toEpDate(value);
  if (!date) return null;
  const p = parts(date);
  return `${p.year}-${p.month}-${p.day}`;
}

/** `YYYY-MM-DD HH:mm[:ss]`（上海时间）；解析不了原样返回，空值给破折号。 */
export function formatEpDateTime(value: unknown, withSeconds = false): string {
  if (value == null || value === "") return "—";
  const date = toEpDate(value as DateInput);
  if (!date) return String(value);
  const p = parts(date);
  const base = `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
  return withSeconds ? `${base}:${p.second}` : base;
}

/** `HH:mm[:ss]`（上海时间）。 */
export function formatEpTime(value: unknown, withSeconds = false): string {
  const text = formatEpDateTime(value, withSeconds);
  return text.includes(" ") ? text.split(" ")[1] : text;
}

/** 按语言格式化，但时区固定为上海。 */
export function epLocaleString(value: DateInput, locale?: string, options: Intl.DateTimeFormatOptions = {}): string {
  const date = toEpDate(value);
  if (!date) return value == null || value === "" ? "—" : String(value);
  const hasFields = Object.keys(options).some((key) => ["year", "month", "day", "hour", "minute", "second", "weekday", "dateStyle", "timeStyle"].includes(key));
  return date.toLocaleString(locale, { ...(hasFields ? {} : { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" }), ...options, timeZone: EP_TIME_ZONE });
}

export function epLocaleDateString(value: DateInput, locale?: string, options: Intl.DateTimeFormatOptions = {}): string {
  const date = toEpDate(value);
  if (!date) return value == null || value === "" ? "—" : String(value);
  return date.toLocaleDateString(locale, { ...options, timeZone: EP_TIME_ZONE });
}

export function epLocaleTimeString(value: DateInput, locale?: string, options: Intl.DateTimeFormatOptions = {}): string {
  const date = toEpDate(value);
  if (!date) return value == null || value === "" ? "—" : String(value);
  return date.toLocaleTimeString(locale, { ...options, timeZone: EP_TIME_ZONE });
}

/** 本机系统时区（只用于提示"计划任务按本机时区执行"，不用于显示事件时间）。 */
export function systemTimeZone(): string {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch { return "UTC"; }
}

/** 把"本机时区的 HH:mm"换算成上海的 HH:mm（同一天内的偏移，不处理跨日期的日期变化）。 */
export function shanghaiClockFor(hour: number, minute: number, systemZone: string, now: Date = new Date()): string | null {
  try {
    // 取"今天在 systemZone 的 hour:minute"对应的瞬间，再用上海时区格式化。
    const day = new Intl.DateTimeFormat("en-CA", { timeZone: systemZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(now);
    const guess = new Date(`${day}T${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}:00Z`);
    const offset = (zone: string, at: Date) => {
      const f = new Intl.DateTimeFormat("en-CA", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
      const p: Record<string, string> = {};
      for (const part of f.formatToParts(at)) p[part.type] = part.value;
      return Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour % 24, +p.minute, +p.second) - at.getTime();
    };
    const instant = new Date(guess.getTime() - offset(systemZone, guess));
    return formatEpTime(instant);
  } catch { return null; }
}
