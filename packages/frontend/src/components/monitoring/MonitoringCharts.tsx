import { motion } from "framer-motion";
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
  Legend,
  PieChart,
  Pie,
  Cell,
} from "recharts";
import { Activity, Cpu, Server } from "lucide-react";
import { GlassCard } from "@/components/ui";

const PIE_COLORS = ["#FF8FAB", "#7EC8E3", "#B19CD9", "#6FCF97", "#F2C94C"];

const itemVariant = {
  hidden: { opacity: 0, y: 20 },
  show: { opacity: 1, y: 0 },
};

function formatNum(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(2)}K`;
  return n.toLocaleString();
}

interface MonitoringChartsProps {
  actionChartData: Array<{ name: string; 成功: number; 失败: number }>;
  tokenPieData: Array<{ name: string; value: number }>;
  charTickData: Array<{ name: string; ticks: number }>;
  httpReqData: Array<{ name: string; 请求数: number }>;
}

export function MonitoringCharts({
  actionChartData,
  tokenPieData,
  charTickData,
  httpReqData,
}: MonitoringChartsProps) {
  return (
    <>
      {actionChartData.length > 0 && (
        <motion.div variants={itemVariant}>
          <GlassCard hover={false}>
            <h3 className="font-semibold text-sakura-600 mb-1 flex items-center gap-2 text-lg">
              <Cpu className="w-5 h-5" />
              Action 执行统计（Top 10）
            </h3>
            <p className="text-xs text-twilight-400 mb-4 ml-7">各 Action 的成功/失败次数</p>
            <div className="w-full h-72">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart
                  data={actionChartData}
                  margin={{ top: 10, right: 20, left: 0, bottom: 10 }}
                >
                  <CartesianGrid strokeDasharray="3 3" stroke="rgba(122,95,195,0.15)" />
                  <XAxis
                    dataKey="name"
                    tick={{ fill: "#7a5fc3", fontSize: 11 }}
                    angle={-30}
                    textAnchor="end"
                    height={60}
                  />
                  <YAxis
                    tick={{ fill: "#7a5fc3", fontSize: 12 }}
                    tickFormatter={(v) => formatNum(v)}
                  />
                  <Tooltip
                    contentStyle={{
                      background: "rgba(255,255,255,0.9)",
                      backdropFilter: "blur(10px)",
                      border: "1px solid rgba(255,143,171,0.3)",
                      borderRadius: "12px",
                      fontSize: "13px",
                    }}
                  />
                  <Legend />
                  <Bar dataKey="成功" stackId="a" fill="#6FCF97" radius={[0, 0, 0, 0]} />
                  <Bar dataKey="失败" stackId="a" fill="#FF8FAB" radius={[8, 8, 0, 0]} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </GlassCard>
        </motion.div>
      )}

      {(tokenPieData.length > 0 || charTickData.length > 0) && (
        <motion.div variants={itemVariant}>
          <div className="grid md:grid-cols-2 gap-4">
            {tokenPieData.length > 0 && (
              <GlassCard hover={false}>
                <h3 className="font-semibold text-twilight-500 mb-1 flex items-center gap-2 text-lg">
                  <Cpu className="w-5 h-5" />
                  LLM Token 分布
                </h3>
                <p className="text-xs text-twilight-400 mb-4 ml-7">按模型分组的 Token 使用量</p>
                <div className="w-full h-64">
                  <ResponsiveContainer width="100%" height="100%">
                    <PieChart>
                      <Pie
                        data={tokenPieData}
                        cx="50%"
                        cy="50%"
                        labelLine={false}
                        label={({ name, percent }) =>
                          `${name} ${((percent ?? 0) * 100).toFixed(0)}%`
                        }
                        outerRadius={80}
                        fill="#8884d8"
                        dataKey="value"
                      >
                        {tokenPieData.map((_, index) => (
                          <Cell
                            key={`cell-${index}`}
                            fill={PIE_COLORS[index % PIE_COLORS.length] ?? "#FF8FAB"}
                          />
                        ))}
                      </Pie>
                      <Tooltip
                        formatter={(v) => [formatNum(Number(v)), "Tokens"]}
                        contentStyle={{
                          background: "rgba(255,255,255,0.9)",
                          backdropFilter: "blur(10px)",
                          border: "1px solid rgba(255,143,171,0.3)",
                          borderRadius: "12px",
                        }}
                      />
                    </PieChart>
                  </ResponsiveContainer>
                </div>
              </GlassCard>
            )}

            {charTickData.length > 0 && (
              <GlassCard hover={false}>
                <h3 className="font-semibold text-sakura-600 mb-1 flex items-center gap-2 text-lg">
                  <Activity className="w-5 h-5" />
                  角色 Tick 排行（Top 5）
                </h3>
                <p className="text-xs text-twilight-400 mb-4 ml-7">各角色累计 Tick 执行次数</p>
                <div className="w-full h-64">
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart
                      data={charTickData}
                      layout="vertical"
                      margin={{ top: 5, right: 20, left: 20, bottom: 5 }}
                    >
                      <CartesianGrid strokeDasharray="3 3" stroke="rgba(122,95,195,0.15)" />
                      <XAxis
                        type="number"
                        tick={{ fill: "#7a5fc3", fontSize: 12 }}
                        tickFormatter={(v) => formatNum(v)}
                      />
                      <YAxis
                        type="category"
                        dataKey="name"
                        tick={{ fill: "#7a5fc3", fontSize: 11 }}
                        width={80}
                      />
                      <Tooltip
                        contentStyle={{
                          background: "rgba(255,255,255,0.9)",
                          backdropFilter: "blur(10px)",
                          border: "1px solid rgba(255,143,171,0.3)",
                          borderRadius: "12px",
                        }}
                      />
                      <Bar dataKey="ticks" name="Tick 次数" fill="#7EC8E3" radius={[0, 8, 8, 0]} />
                    </BarChart>
                  </ResponsiveContainer>
                </div>
              </GlassCard>
            )}
          </div>
        </motion.div>
      )}

      {httpReqData.length > 0 && (
        <motion.div variants={itemVariant}>
          <GlassCard hover={false}>
            <h3 className="font-semibold text-twilight-500 mb-1 flex items-center gap-2 text-lg">
              <Server className="w-5 h-5" />
              HTTP 请求排行（Top 5）
            </h3>
            <p className="text-xs text-twilight-400 mb-4 ml-7">请求次数最多的 API 路径</p>
            <div className="w-full h-56">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart
                  data={httpReqData}
                  layout="vertical"
                  margin={{ top: 5, right: 20, left: 40, bottom: 5 }}
                >
                  <CartesianGrid strokeDasharray="3 3" stroke="rgba(122,95,195,0.15)" />
                  <XAxis
                    type="number"
                    tick={{ fill: "#7a5fc3", fontSize: 12 }}
                    tickFormatter={(v) => formatNum(v)}
                  />
                  <YAxis
                    type="category"
                    dataKey="name"
                    tick={{ fill: "#7a5fc3", fontSize: 10 }}
                    width={120}
                  />
                  <Tooltip
                    contentStyle={{
                      background: "rgba(255,255,255,0.9)",
                      backdropFilter: "blur(10px)",
                      border: "1px solid rgba(255,143,171,0.3)",
                      borderRadius: "12px",
                    }}
                  />
                  <Bar dataKey="请求数" fill="#B19CD9" radius={[0, 8, 8, 0]} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </GlassCard>
        </motion.div>
      )}
    </>
  );
}
