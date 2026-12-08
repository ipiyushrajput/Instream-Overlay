import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api.js";
import { PageBody, PageHeader } from "../components/layout/PageHeader";
import { Card, CardHeader, EmptyState, LiveChip } from "../components/ui";

export default function ChannelList() {
  const [channels, setChannels] = useState([]);
  const [loaded, setLoaded] = useState(false);
  async function refresh() {
    try { setChannels(await api.listChannels()); } catch { /* */ } finally { setLoaded(true); }
  }
  useEffect(() => { refresh(); }, []);
  async function del(id) { await api.deleteChannel(id).catch(() => {}); refresh(); }

  return (
    <div>
      <PageHeader title="Channels"
                  subtitle="Every mirrored channel, its origin and whether it is on air."
                  actions={<button className="btn-ghost btn-sm" onClick={refresh}>Refresh</button>} />
      <PageBody>
        <Card>
          <CardHeader title="Your channels"
                      subtitle={loaded ? `${channels.length} channel${channels.length === 1 ? "" : "s"}` : "Loading…"} />
          {loaded && channels.length === 0 ? (
            <>
              <div className="card-divider" />
              <EmptyState title="No channels yet" detail="Use “Register channel” to mirror an HLS origin." />
            </>
          ) : (
            <div className="overflow-x-auto">
              <table className="table table-hover">
                <thead>
                  <tr><th>Channel</th><th>Origin</th><th>Status</th><th className="text-right">Actions</th></tr>
                </thead>
                <tbody>
                  {channels.map((c) => {
                    const stopped = c.status === "stopped";
                    return (
                      <tr key={c.id}>
                        <td className="font-semibold">
                          <Link className="text-brand-600 hover:underline" to={`/channel/${c.id}`}>{c.name}</Link>
                        </td>
                        <td className="max-w-[420px]">
                          <span className="mono block truncate text-ink-muted" title={c.master_url}>{c.master_url}</span>
                        </td>
                        <td><LiveChip label={stopped ? "Stopped" : "Active"} live={!stopped} /></td>
                        <td>
                          <div className="flex justify-end gap-2">
                            <Link className="btn-primary btn-sm" to={`/channel/${c.id}`}>Open</Link>
                            <button className="btn-ghost btn-sm text-pink-600" onClick={() => del(c.id)}>Delete</button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </PageBody>
    </div>
  );
}
