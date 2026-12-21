/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // The monitoring API key lives in a server env var and is only ever read in
  // route handlers; nothing here begins with NEXT_PUBLIC_.
};

export default nextConfig;
