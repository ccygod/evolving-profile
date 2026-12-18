import { existsSync } from "node:fs";
import path from "node:path";
import { EP_STATE_ROOT } from "./ep-state-paths";

/**
 * 宿主接入相关文件（注册表、ep-host.py、MCP 入口）的来源目录。
 *
 * 环境变量 EVOLVING_PROFILE_HOST_SOURCE_ROOT 是启动时写进 LaunchAgent 的，目录被清理或换版本后会指向不存在的位置，
 * 以前所有读取方都直接信它：宿主接入页 503、概览里宿主列表空白、"已安装 MCP 入口"永远显示未知。
 * 现在按"文件真的存在"逐个候选检查，取第一个能用的；都不行才报缺失，并带上试过的位置。
 */
export type HostSourceNeed = "registry" | "script" | "adapter";

const NEED_FILE: Record<HostSourceNeed, string> = {
  registry: path.join("config", "host-integrations.v1.json"),
  script: path.join("scripts", "ep-host.py"),
  adapter: path.join("host-adapter", "evolving_profile_controller_mcp.py"),
};

export function hostSourceRootCandidates(env: Record<string, string | undefined> = process.env, cwd: string = process.cwd(), stateRoot: string = EP_STATE_ROOT): string[] {
  const list = [env.EVOLVING_PROFILE_HOST_SOURCE_ROOT, path.join(stateRoot, "runtime"), path.resolve(cwd, ".."), cwd]
    .filter((value): value is string => Boolean(value));
  return [...new Set(list)];
}

export type HostSourceResolution = { root: string | null; tried: string[]; configuredMissing: boolean };

export function resolveHostSourceRoot(
  need: HostSourceNeed,
  options: { env?: Record<string, string | undefined>; cwd?: string; stateRoot?: string; exists?: (file: string) => boolean } = {},
): HostSourceResolution {
  const env = options.env ?? process.env;
  const exists = options.exists ?? existsSync;
  const candidates = hostSourceRootCandidates(env, options.cwd, options.stateRoot);
  const found = candidates.find((root) => exists(path.join(root, NEED_FILE[need]))) ?? null;
  const configured = env.EVOLVING_PROFILE_HOST_SOURCE_ROOT;
  return { root: found, tried: candidates, configuredMissing: Boolean(configured) && found !== configured };
}
