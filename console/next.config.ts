import type { NextConfig } from "next";
import path from "path";
import { readFileSync } from "fs";
import createNextIntlPlugin from "next-intl/plugin";

const withNextIntl = createNextIntlPlugin("./src/i18n/request.ts");

const basePath = process.env.NEXT_PUBLIC_BASE_PATH || '';

// Use a port-scoped distDir so multiple dev instances don't collide on the lock file
const distDir = process.env.PORT && process.env.PORT !== '9999'
  ? `.next-${process.env.PORT}`
  : '.next';

// Maximum upload/request body size for file retain. Next.js buffers request
// bodies that pass through middleware/proxy (the auth middleware does, for
// /api/files/retain) and truncates anything over this limit (default 10MB),
// which silently corrupts large document uploads. Default to 100MB to match the
// dataplane's HINDSIGHT_API_FILE_CONVERSION_MAX_BATCH_SIZE_MB default; accepts a
// human-readable size string ('100mb', '1gb') or a number of bytes.
type SizeLimit = NonNullable<NonNullable<NextConfig['experimental']>['proxyClientMaxBodySize']>;
const maxUploadEnv = process.env.EVOLVING_PROFILE_MAX_UPLOAD_SIZE;
const maxUploadBodySize: SizeLimit = maxUploadEnv
  ? (/^\d+$/.test(maxUploadEnv) ? Number(maxUploadEnv) : (maxUploadEnv as SizeLimit))
  : '100mb';

// 仓库根 VERSION 在构建时写入，供界面在运行态发布清单读不到时兜底显示；源码里不再写死任何版本号。
let buildVersion = '';
try { buildVersion = readFileSync(path.resolve(__dirname, '..', 'VERSION'), 'utf8').trim(); } catch { /* 没有 VERSION 就不显示 */ }

const nextConfig: NextConfig = {
  env: { NEXT_PUBLIC_EP_BUILD_VERSION: buildVersion },
  output: 'standalone',
  distDir,
  basePath: basePath,
  assetPrefix: basePath,
  // Disable request logging in production
  logging: false,
  experimental: {
    proxyClientMaxBodySize: maxUploadBodySize,
  },
  // Set the monorepo root explicitly to avoid detecting wrong lockfiles in parent directories
  turbopack: {
    root: path.resolve(__dirname, '..'),
  },
};

export default withNextIntl(nextConfig);
