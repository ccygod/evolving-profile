"use client";

import { useEffect, useState } from "react";

/** 构建时从仓库根 VERSION 写入的版本号（next.config.ts 的 env）：它就是这份控制台代码对应的版本。 */
const BUILD_VERSION = (process.env.NEXT_PUBLIC_EP_BUILD_VERSION || "").trim();

let cached: string | null | undefined;
let pending: Promise<string | null> | null = null;

/** 从 /api/version 读运行态发布清单里的 product_version；失败返回 null。同一页面只请求一次。 */
export function loadProductVersion(): Promise<string | null> {
  if (cached !== undefined) return Promise.resolve(cached);
  if (!pending) {
    pending = fetch("/api/version", { cache: "no-store" })
      .then((res) => (res.ok ? res.json() : null))
      .then((body: { evolving_profile?: { product_version?: unknown } } | null) => {
        const value = body?.evolving_profile?.product_version;
        cached = typeof value === "string" && value.trim() ? value.trim() : null;
        return cached;
      })
      .catch(() => {
        cached = null;
        return null;
      });
  }
  return pending;
}

/** 版本号：先用构建时版本（与页面代码一致，不会被没更新的清单带偏），没有再读运行态发布清单，都没有就是 null（界面不显示版本，也不写死任何版本）。 */
export function useProductVersion(): string | null {
  const [version, setVersion] = useState<string | null>(cached ?? null);
  useEffect(() => {
    let active = true;
    void loadProductVersion().then((value) => {
      if (active) setVersion(value);
    });
    return () => {
      active = false;
    };
  }, []);
  return BUILD_VERSION || version || null;
}
