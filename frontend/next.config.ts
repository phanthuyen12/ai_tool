import type { NextConfig } from "next";

// In Docker the API is reachable at http://backend:8000 (compose service name).
// Running locally outside Docker, override with INTERNAL_API_URL=http://127.0.0.1:8010.
const internalApi = process.env.INTERNAL_API_URL || "http://backend:8000";

const nextConfig: NextConfig = {
  output: "standalone",
  async rewrites() {
    return [
      {
        source: "/api/v1/:path*",
        destination: `${internalApi}/api/v1/:path*`,
      },
    ];
  },
};

export default nextConfig;
