import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'package:echobox_app/providers/app_providers.dart';

class SettingsPage extends ConsumerStatefulWidget {
  const SettingsPage({super.key});

  @override
  ConsumerState<SettingsPage> createState() => _SettingsPageState();
}

class _SettingsPageState extends ConsumerState<SettingsPage> {
  late final TextEditingController _serverCtrl;
  late final TextEditingController _tokenCtrl;

  final _textBaseCtrl = TextEditingController();
  final _textModelCtrl = TextEditingController();
  final _textKeyCtrl = TextEditingController();

  final _visionBaseCtrl = TextEditingController();
  final _visionModelCtrl = TextEditingController();
  final _visionKeyCtrl = TextEditingController();

  final _biliCookieCtrl = TextEditingController();
  final _heyboxCookieCtrl = TextEditingController();

  bool _dailyEnabled = true;
  int _dailyHour = 22;
  bool _weeklyEnabled = true;
  int _weeklyHour = 22;

  Map<String, dynamic>? _remote;
  bool _loadingRemote = false;

  @override
  void initState() {
    super.initState();
    final prefs = ref.read(appPrefsProvider);
    _serverCtrl = TextEditingController(text: prefs.serverUrl);
    _tokenCtrl = TextEditingController(text: prefs.accessToken);
    if (prefs.isConfigured) {
      _fetchRemoteSettings();
    }
  }

  @override
  void dispose() {
    _serverCtrl.dispose();
    _tokenCtrl.dispose();
    _textBaseCtrl.dispose();
    _textModelCtrl.dispose();
    _textKeyCtrl.dispose();
    _visionBaseCtrl.dispose();
    _visionModelCtrl.dispose();
    _visionKeyCtrl.dispose();
    _biliCookieCtrl.dispose();
    _heyboxCookieCtrl.dispose();
    super.dispose();
  }

  Future<void> _saveServerConnection() async {
    await ref.read(appPrefsProvider).saveConnection(
          serverUrl: _serverCtrl.text,
          accessToken: _tokenCtrl.text,
        );
    ref.read(feedRefreshTickProvider.notifier).state++;
    ref.read(todoRefreshTickProvider.notifier).state++;
    ref.read(digestRefreshTickProvider.notifier).state++;
    await _fetchRemoteSettings();
    if (mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('✅ 服务器连接已保存（系统分享浮窗同步生效）')),
      );
    }
  }

  Future<void> _fetchRemoteSettings() async {
    setState(() => _loadingRemote = true);
    try {
      final data = await ref.read(apiClientProvider).getSettings();
      final llm = data['llm'] as Map<String, dynamic>? ?? {};
      final text = llm['text'] as Map<String, dynamic>? ?? {};
      final vision = llm['vision'] as Map<String, dynamic>? ?? {};

      _textBaseCtrl.text = text['base_url'] as String? ?? 'https://api.openai.com/v1';
      _textModelCtrl.text = text['model'] as String? ?? 'gpt-4o-mini';
      _visionBaseCtrl.text = vision['base_url'] as String? ?? _textBaseCtrl.text;
      _visionModelCtrl.text = vision['model'] as String? ?? _textModelCtrl.text;

      final sched = data['digest_schedule'] as Map<String, dynamic>? ?? {};
      _dailyEnabled = sched['daily_enabled'] as bool? ?? true;
      _dailyHour = (sched['daily_hour'] as num?)?.toInt() ?? 22;
      _weeklyEnabled = sched['weekly_enabled'] as bool? ?? true;
      _weeklyHour = (sched['weekly_hour'] as num?)?.toInt() ?? 22;

      if (mounted) {
        setState(() {
          _remote = data;
          _loadingRemote = false;
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() => _loadingRemote = false);
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(content: Text('拉取云端配置失败：$e')),
        );
      }
    }
  }

  Future<void> _saveLlm() async {
    await ref.read(apiClientProvider).updateSettingsSection('llm', {
      'text': {
        'base_url': _textBaseCtrl.text.trim(),
        'model': _textModelCtrl.text.trim(),
        if (_textKeyCtrl.text.trim().isNotEmpty) 'api_key': _textKeyCtrl.text.trim(),
      },
      'vision': {
        'base_url': _visionBaseCtrl.text.trim(),
        'model': _visionModelCtrl.text.trim(),
        if (_visionKeyCtrl.text.trim().isNotEmpty) 'api_key': _visionKeyCtrl.text.trim(),
      },
    });
    _textKeyCtrl.clear();
    _visionKeyCtrl.clear();
    await _fetchRemoteSettings();
    if (mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('✅ 大模型配置已加密保存')),
      );
    }
  }

  Future<void> _saveCookies() async {
    final payload = <String, dynamic>{};
    if (_biliCookieCtrl.text.trim().isNotEmpty) {
      payload['bilibili_sessdata'] = _biliCookieCtrl.text.trim();
    }
    if (_heyboxCookieCtrl.text.trim().isNotEmpty) {
      payload['heybox_cookie'] = _heyboxCookieCtrl.text.trim();
    }
    if (payload.isEmpty) return;

    await ref.read(apiClientProvider).updateSettingsSection('cookies', payload);
    _biliCookieCtrl.clear();
    _heyboxCookieCtrl.clear();
    await _fetchRemoteSettings();
    if (mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('✅ Cookie 已加密热更新')),
      );
    }
  }

  Future<void> _testTarget(String target) async {
    final res = await ref.read(apiClientProvider).testConnection(target);
    if (mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text('${res['ok'] == true ? '✅' : '❌'} ${res['message']}'),
        ),
      );
    }
  }

  Future<void> _openPromptEditor(String key, String currentPrompt) async {
    final ctrl = TextEditingController(text: currentPrompt);
    final saved = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text('编辑 Prompt：$key'),
        content: SizedBox(
          width: double.maxFinite,
          child: TextField(
            controller: ctrl,
            maxLines: 12,
            style: const TextStyle(fontSize: 12.5),
            decoration: const InputDecoration(border: OutlineInputBorder()),
          ),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('取消')),
          FilledButton(
            onPressed: () async {
              await ref.read(apiClientProvider).updateSettingsSection('prompts', {
                'prompts': {key: ctrl.text},
              });
              if (ctx.mounted) Navigator.pop(ctx, true);
            },
            child: const Text('保存'),
          ),
        ],
      ),
    );
    if (saved == true) await _fetchRemoteSettings();
  }

  @override
  Widget build(BuildContext context) {
    final llm = _remote?['llm'] as Map<String, dynamic>? ?? {};
    final cookies = _remote?['cookies'] as Map<String, dynamic>? ?? {};
    final prompts = _remote?['prompts'] as Map<String, dynamic>? ?? {};
    final wecomEnabled = _remote?['wecom_enabled'] == true;

    return Scaffold(
      appBar: AppBar(
        title: const Text('设置与控制台', style: TextStyle(fontWeight: FontWeight.w800)),
        actions: [
          if (_loadingRemote)
            const Padding(
              padding: EdgeInsets.all(14),
              child: SizedBox(width: 18, height: 18, child: CircularProgressIndicator(strokeWidth: 2)),
            )
          else
            IconButton(
              icon: const Icon(Icons.refresh_rounded),
              onPressed: _fetchRemoteSettings,
            ),
        ],
      ),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          _sectionCard(
            title: '1. 云服务器连接',
            subtitle: wecomEnabled ? '企微静默回调：已开启' : '企微静默回调：未配置（可选）',
            children: [
              TextField(
                controller: _serverCtrl,
                decoration: const InputDecoration(
                  labelText: '服务器地址（含 http/https）',
                  hintText: 'https://echobox.yourdomain.com',
                  border: OutlineInputBorder(),
                  isDense: true,
                ),
              ),
              const SizedBox(height: 10),
              TextField(
                controller: _tokenCtrl,
                obscureText: true,
                decoration: const InputDecoration(
                  labelText: 'ACCESS_TOKEN',
                  border: OutlineInputBorder(),
                  isDense: true,
                ),
              ),
              const SizedBox(height: 10),
              Align(
                alignment: Alignment.centerRight,
                child: FilledButton(
                  onPressed: _saveServerConnection,
                  child: const Text('保存并连接'),
                ),
              ),
            ],
          ),
          const SizedBox(height: 12),
          if (_remote != null) ...[
            _sectionCard(
              title: '2. 大模型 API Key（BYOK 双槽位）',
              subtitle:
                  '文本槽位：${(llm['text']?['is_configured'] == true) ? llm['text']['api_key_masked'] : "未配置"}  |  视觉槽位：${(llm['vision']?['is_configured'] == true) ? llm['vision']['api_key_masked'] : "未配置"}',
              children: [
                const Text('文本/日报模型', style: TextStyle(fontWeight: FontWeight.w700, fontSize: 13)),
                const SizedBox(height: 6),
                TextField(
                  controller: _textBaseCtrl,
                  decoration: const InputDecoration(labelText: 'Base URL', border: OutlineInputBorder(), isDense: true),
                ),
                const SizedBox(height: 8),
                TextField(
                  controller: _textModelCtrl,
                  decoration: const InputDecoration(labelText: 'Model（如 deepseek-chat / gemini-2.5-flash）', border: OutlineInputBorder(), isDense: true),
                ),
                const SizedBox(height: 8),
                TextField(
                  controller: _textKeyCtrl,
                  obscureText: true,
                  decoration: const InputDecoration(labelText: '新 API Key（留空保持不变）', border: OutlineInputBorder(), isDense: true),
                ),
                const Divider(height: 24),
                const Text('截图多模态视觉模型', style: TextStyle(fontWeight: FontWeight.w700, fontSize: 13)),
                const SizedBox(height: 6),
                TextField(
                  controller: _visionBaseCtrl,
                  decoration: const InputDecoration(labelText: 'Vision Base URL', border: OutlineInputBorder(), isDense: true),
                ),
                const SizedBox(height: 8),
                TextField(
                  controller: _visionModelCtrl,
                  decoration: const InputDecoration(labelText: 'Vision Model（如 gemini-2.5-flash / qwen-vl-plus）', border: OutlineInputBorder(), isDense: true),
                ),
                const SizedBox(height: 8),
                TextField(
                  controller: _visionKeyCtrl,
                  obscureText: true,
                  decoration: const InputDecoration(labelText: '新 Vision API Key（留空保持不变）', border: OutlineInputBorder(), isDense: true),
                ),
                const SizedBox(height: 12),
                Wrap(
                  spacing: 8,
                  runSpacing: 8,
                  children: [
                    OutlinedButton(onPressed: () => _testTarget('llm_text'), child: const Text('测试文本模型')),
                    OutlinedButton(onPressed: () => _testTarget('llm_vision'), child: const Text('测试视觉模型')),
                    FilledButton(onPressed: _saveLlm, child: const Text('保存模型配置')),
                  ],
                ),
              ],
            ),
            const SizedBox(height: 12),
            _sectionCard(
              title: '3. 站点 Cookie 在线热更新',
              subtitle:
                  'B站：${cookies['bilibili_configured'] == true ? cookies['bilibili_sessdata_masked'] : "未配置"}  |  小黑盒：${cookies['heybox_configured'] == true ? cookies['heybox_cookie_masked'] : "未配置"}',
              children: [
                TextField(
                  controller: _biliCookieCtrl,
                  obscureText: true,
                  decoration: const InputDecoration(
                    labelText: '更新 B站 SESSDATA（拉取 AI 字幕必需）',
                    border: OutlineInputBorder(),
                    isDense: true,
                  ),
                ),
                const SizedBox(height: 8),
                TextField(
                  controller: _heyboxCookieCtrl,
                  obscureText: true,
                  decoration: const InputDecoration(
                    labelText: '更新小黑盒 Cookie（绕风控抓热评）',
                    border: OutlineInputBorder(),
                    isDense: true,
                  ),
                ),
                const SizedBox(height: 10),
                Wrap(
                  spacing: 8,
                  runSpacing: 8,
                  children: [
                    OutlinedButton(
                      onPressed: () => _testTarget('cookie_bilibili'),
                      child: const Text('检测 B站登录态'),
                    ),
                    FilledButton(onPressed: _saveCookies, child: const Text('热更新 Cookie')),
                  ],
                ),
              ],
            ),
            const SizedBox(height: 12),
            _sectionCard(
              title: '4. Prompt 模板工坊',
              subtitle: '按内容来源独立微调 AI 分块总结风格',
              children: prompts.entries
                  .map(
                    (e) => ListTile(
                      contentPadding: EdgeInsets.zero,
                      dense: true,
                      title: Text(e.key, style: const TextStyle(fontWeight: FontWeight.w600)),
                      trailing: const Icon(Icons.edit_outlined, size: 18),
                      onTap: () => _openPromptEditor(e.key, e.value.toString()),
                    ),
                  )
                  .toList(),
            ),
            const SizedBox(height: 12),
            _sectionCard(
              title: '5. 日报 / 周报定时调度',
              subtitle: '当日无新增情报时自动跳过，不浪费 Token',
              children: [
                SwitchListTile(
                  contentPadding: EdgeInsets.zero,
                  title: Text('每晚 $_dailyHour:00 自动生成日报'),
                  value: _dailyEnabled,
                  onChanged: (v) => setState(() => _dailyEnabled = v),
                ),
                SwitchListTile(
                  contentPadding: EdgeInsets.zero,
                  title: Text('每周日 $_weeklyHour:00 自动生成跨平台周报'),
                  value: _weeklyEnabled,
                  onChanged: (v) => setState(() => _weeklyEnabled = v),
                ),
                Align(
                  alignment: Alignment.centerRight,
                  child: FilledButton(
                    onPressed: () async {
                      await ref.read(apiClientProvider).updateSettingsSection('digest_schedule', {
                        'daily_enabled': _dailyEnabled,
                        'daily_hour': _dailyHour,
                        'daily_minute': 0,
                        'weekly_enabled': _weeklyEnabled,
                        'weekly_day_of_week': 'sun',
                        'weekly_hour': _weeklyHour,
                        'weekly_minute': 0,
                      });
                      if (context.mounted) {
                        ScaffoldMessenger.of(context).showSnackBar(
                          const SnackBar(content: Text('✅ 定时调度已热更新')),
                        );
                      }
                    },
                    child: const Text('保存定时设置'),
                  ),
                ),
              ],
            ),
          ],
          const SizedBox(height: 28),
        ],
      ),
    );
  }

  Widget _sectionCard({
    required String title,
    String? subtitle,
    required List<Widget> children,
  }) {
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(title, style: const TextStyle(fontSize: 15, fontWeight: FontWeight.w800)),
            if (subtitle != null) ...[
              const SizedBox(height: 4),
              Text(subtitle, style: const TextStyle(fontSize: 12, color: Color(0xFF6B7280))),
            ],
            const SizedBox(height: 12),
            ...children,
          ],
        ),
      ),
    );
  }
}
