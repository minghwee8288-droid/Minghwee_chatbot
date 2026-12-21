export function Unreachable({ error }: { error: string | null }) {
  return (
    <div className="rounded-2xl bg-red-50 px-5 py-4 text-red-800 ring-1 ring-red-200">
      <div className="text-lg font-semibold">Bot unreachable</div>
      <p className="mt-1 text-sm">
        The dashboard could not reach the chatbot&apos;s monitoring API. The bot itself may be down, or the API may be unset
        (MONITOR_API_KEY on the server, MONITOR_API_URL here). The page keeps retrying every 60 seconds.
      </p>
      {error && <p className="mt-2 text-xs text-red-600">{error}</p>}
    </div>
  );
}
