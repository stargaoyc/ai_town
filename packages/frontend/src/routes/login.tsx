import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { motion } from "framer-motion";
import { User, Lock, Sparkles, Compass } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/stores/auth";
import { AnimeButton } from "@/components/ui";

export const Route = createFileRoute("/login")({
  component: LoginPage,
});

function LoginPage() {
  const login = useAuthStore((s) => s.login);
  const loginDemoGuest = useAuthStore((s) => s.loginDemoGuest);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [guestLoading, setGuestLoading] = useState(false);
  const [demoGuestEnabled, setDemoGuestEnabled] = useState(false);

  useEffect(() => {
    let active = true;
    api
      .getHealth()
      .then((res) => {
        if (active && res.demo_guest_enabled) {
          setDemoGuestEnabled(true);
        }
      })
      .catch(() => {
        // 健康检查不可达时保持隐藏访客入口，不干扰普通登录
      });
    return () => {
      active = false;
    };
  }, []);

  const handleDemoGuestLogin = async () => {
    setGuestLoading(true);
    setError("");
    const result = await loginDemoGuest();
    setGuestLoading(false);
    if (result.success) {
      window.location.href = "/";
    } else {
      setError(result.error || "访客试玩暂不可用");
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!username.trim() || !password) {
      setError("请输入账号和密码");
      return;
    }
    setLoading(true);
    setError("");
    // 密码保留原始字符（禁止 trim，与后端登录校验一致，避免含首尾空格的密钥无法登录）
    const result = await login(username.trim(), password);
    setLoading(false);
    if (result.success) {
      // 使用硬跳转确保完全重新初始化（避免界面不完整）
      window.location.href = "/";
    } else {
      setError(result.error || "登录失败");
    }
  };

  return (
    <div className="min-h-screen flex items-center justify-center p-4 relative">
      <motion.div
        initial={{ opacity: 0, scale: 0.9 }}
        animate={{ opacity: 1, scale: 1 }}
        transition={{ duration: 0.5 }}
        className="relative z-10 w-full max-w-md"
      >
        <div className="bg-white/70 backdrop-blur-2xl rounded-[2rem] p-8 border border-white/60 shadow-[0_20px_60px_rgba(255,143,171,0.25)]">
          <div className="text-center mb-8">
            <motion.div
              className="inline-flex items-center justify-center w-20 h-20 rounded-2xl bg-gradient-to-br from-sakura-400 to-twilight-400 mb-4 shadow-lg"
              animate={{ rotate: [0, 5, -5, 0] }}
              transition={{ duration: 4, repeat: Infinity }}
            >
              <Sparkles className="w-10 h-10 text-white" />
            </motion.div>
            <h1 className="text-3xl font-bold bg-gradient-to-r from-sakura-500 via-twilight-400 to-sky-soft-500 bg-clip-text text-transparent">
              AI Town
            </h1>
            <p className="text-sm text-twilight-400 mt-2">二次元 AI 小镇陪伴智能体</p>
          </div>

          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="relative">
              <label htmlFor="login-username" className="sr-only">
                账号
              </label>
              <User className="absolute left-4 top-1/2 -translate-y-1/2 w-5 h-5 text-sakura-400" />
              <input
                id="login-username"
                type="text"
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="账号"
                className="w-full pl-12 pr-4 py-3 rounded-xl bg-white/60 border border-sakura-200/60 text-twilight-700 placeholder:text-twilight-300 focus:outline-none focus:ring-2 focus:ring-sakura-400/50 focus:border-transparent transition-all"
                autoFocus
              />
            </div>
            <div className="relative">
              <label htmlFor="login-password" className="sr-only">
                密码
              </label>
              <Lock className="absolute left-4 top-1/2 -translate-y-1/2 w-5 h-5 text-sakura-400" />
              <input
                id="login-password"
                type="password"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="密码"
                className="w-full pl-12 pr-4 py-3 rounded-xl bg-white/60 border border-sakura-200/60 text-twilight-700 placeholder:text-twilight-300 focus:outline-none focus:ring-2 focus:ring-sakura-400/50 focus:border-transparent transition-all"
              />
            </div>

            {error && (
              <motion.div
                initial={{ opacity: 0, y: -10 }}
                animate={{ opacity: 1, y: 0 }}
                className="px-4 py-2.5 rounded-xl bg-red-50/90 border border-red-200/50 text-red-600 text-sm"
              >
                {error}
              </motion.div>
            )}

            <AnimeButton
              type="submit"
              disabled={loading || guestLoading}
              className="w-full py-3 text-base"
            >
              {loading ? "登录中..." : "登录小镇"}
            </AnimeButton>
          </form>

          {demoGuestEnabled && (
            <div className="mt-4 pt-4 border-t border-sakura-200/50 space-y-2">
              <button
                type="button"
                disabled={loading || guestLoading}
                onClick={handleDemoGuestLogin}
                className="w-full py-2.5 px-4 rounded-xl bg-gradient-to-r from-sky-soft-50 to-sakura-50 border border-sakura-200/70 text-sakura-600 text-sm font-medium hover:from-sky-soft-100 hover:to-sakura-100 transition-all inline-flex items-center justify-center gap-2 disabled:opacity-50"
              >
                <Compass className="w-4 h-4" />
                {guestLoading ? "正在进入小镇..." : "一键以远方访客身份试玩（免输密码）"}
              </button>
              <p className="text-[11px] text-center text-twilight-400">
                演示环境专属低权限体验视角，可直接逛 2D 小镇并与居民对话
              </p>
            </div>
          )}

          {/* 默认凭据提示仅在开发构建显示，生产部署不向未登录访客泄露管理员账号名 */}
          {import.meta.env.DEV && (
            <div className="mt-6 text-center text-xs text-twilight-400">
              默认账号:{" "}
              <code className="px-2 py-0.5 rounded-lg bg-white/50 text-sakura-500 font-medium">
                admin
              </code>
              {" / "}
              <code className="px-2 py-0.5 rounded-lg bg-white/50 text-sakura-500 font-medium">
                admin123
              </code>
            </div>
          )}

          <p className="mt-5 text-center text-[11px] text-twilight-300 leading-relaxed">
            小镇中的所有居民均为虚拟 AI 智能体（非真实人类），对话内容仅供参考与陪伴体验。
          </p>
        </div>
      </motion.div>
    </div>
  );
}
