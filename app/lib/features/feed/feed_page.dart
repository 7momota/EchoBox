import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:image_picker/image_picker.dart';

import 'package:echobox_app/core/theme/app_theme.dart';
import 'package:echobox_app/features/detail/item_detail_page.dart';
import 'package:echobox_app/models/models.dart';
import 'package:echobox_app/providers/app_providers.dart';

class FeedPage extends ConsumerStatefulWidget {
  final VoidCallback onOpenSettings;
  const FeedPage({super.key, required this.onOpenSettings});

  @override
  ConsumerState<FeedPage> createState() => _FeedPageState();
}

class _FeedPageState extends ConsumerState<FeedPage> {
  final _searchCtrl = TextEditingController();
  String _selectedSource = 'all';
  bool _showArchived = false;
  List<ItemSummary> _items = [];
  Map<String, SemanticSearchHit> _semanticHits = {};
  List<String> _expandedTerms = [];
  bool _semanticMode = false;
  bool _loading = false;
  String? _error;

  static const _filters = [
    ('all', '全部'),
    ('heybox', '小黑盒'),
    ('bilibili', 'B站'),
    ('image', '截图'),
    ('text', '文字'),
    ('web', '网页'),
  ];

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _searchCtrl.dispose();
    super.dispose();
  }

  Future<void> _load() async {
    final prefs = ref.read(appPrefsProvider);
    if (!prefs.isConfigured) {
      setState(() {
        _items = [];
        _loading = false;
        _error = null;
      });
      return;
    }

    setState(() {
      _loading = true;
      _error = null;
      _semanticMode = false;
      _semanticHits = {};
      _expandedTerms = [];
    });
    try {
      final list = await ref.read(apiClientProvider).getItems(
            sourceType: _selectedSource,
            q: _searchCtrl.text,
            isArchived: _showArchived,
          );
      if (mounted) {
        setState(() {
          _items = list;
          _loading = false;
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _error = e.toString();
          _loading = false;
        });
      }
    }
  }

  Future<void> _runSemanticSearch() async {
    final q = _searchCtrl.text.trim();
    if (q.isEmpty) return;
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final res = await ref.read(apiClientProvider).semanticSearch(
            q: q,
            sourceType: _selectedSource,
            isArchived: _showArchived,
          );
      if (mounted) {
        setState(() {
          _semanticMode = true;
          _expandedTerms = res.expandedTerms;
          _semanticHits = {for (final h in res.hits) h.item.id: h};
          _items = res.hits.map((h) => h.item).toList();
          _loading = false;
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _error = e.toString();
          _loading = false;
        });
      }
    }
  }

  Future<void> _showQuickIngestSheet() async {
    final textCtrl = TextEditingController();
    final noteCtrl = TextEditingController();
    final picker = ImagePicker();

    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
      ),
      builder: (ctx) => Padding(
        padding: EdgeInsets.fromLTRB(
          20,
          18,
          20,
          MediaQuery.of(ctx).viewInsets.bottom + 20,
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            const Text(
              '⚡ 快速录入情报',
              style: TextStyle(fontSize: 16, fontWeight: FontWeight.w700),
            ),
            const SizedBox(height: 12),
            TextField(
              controller: textCtrl,
              maxLines: 3,
              decoration: const InputDecoration(
                hintText: '粘贴小黑盒/B站/网页链接，或直接输入随手想法...',
                border: OutlineInputBorder(),
              ),
            ),
            const SizedBox(height: 10),
            TextField(
              controller: noteCtrl,
              decoration: const InputDecoration(
                hintText: '可选批注（如：周末抄配装 / 待跟进）',
                border: OutlineInputBorder(),
                isDense: true,
              ),
            ),
            const SizedBox(height: 14),
            Row(
              children: [
                OutlinedButton.icon(
                  icon: const Icon(Icons.photo_library_outlined, size: 18),
                  label: const Text('选截图上传'),
                  onPressed: () async {
                    final picked = await picker.pickImage(source: ImageSource.gallery);
                    if (picked == null) return;
                    if (!ctx.mounted) return;
                    Navigator.pop(ctx);
                    await ref.read(apiClientProvider).ingestImage(
                          file: File(picked.path),
                          userNote: noteCtrl.text,
                        );
                    if (mounted) {
                      ScaffoldMessenger.of(context).showSnackBar(
                        const SnackBar(content: Text('✅ 截图已上传，视觉模型解析中')),
                      );
                    }
                    await _load();
                  },
                ),
                const Spacer(),
                FilledButton.icon(
                  icon: const Icon(Icons.send_rounded, size: 18),
                  label: const Text('投递'),
                  onPressed: () async {
                    final raw = textCtrl.text.trim();
                    if (raw.isEmpty) return;
                    Navigator.pop(ctx);
                    await ref.read(apiClientProvider).ingestText(
                          rawText: raw,
                          userNote: noteCtrl.text,
                        );
                    if (mounted) {
                      ScaffoldMessenger.of(context).showSnackBar(
                        const SnackBar(content: Text('✅ 已入库，AI 总结中')),
                      );
                    }
                    await _load();
                  },
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    ref.listen<int>(feedRefreshTickProvider, (_, __) => _load());
    final prefs = ref.watch(appPrefsProvider);

    return Scaffold(
      appBar: AppBar(
        title: const Text('EchoBox 情报流', style: TextStyle(fontWeight: FontWeight.w800)),
        actions: [
          IconButton(
            icon: Icon(_showArchived ? Icons.unarchive_outlined : Icons.archive_outlined),
            tooltip: _showArchived ? '查看活跃流' : '查看已归档',
            onPressed: () {
              setState(() => _showArchived = !_showArchived);
              _load();
            },
          ),
        ],
      ),
      floatingActionButton: prefs.isConfigured
          ? FloatingActionButton.extended(
              onPressed: _showQuickIngestSheet,
              icon: const Icon(Icons.add_rounded),
              label: const Text('录入'),
            )
          : null,
      body: !prefs.isConfigured
          ? _buildOnboardingCard()
          : Column(
              children: [
                Container(
                  color: Colors.white,
                  padding: const EdgeInsets.fromLTRB(16, 4, 16, 10),
                  child: Column(
                    children: [
                      Row(
                        children: [
                          Expanded(
                            child: TextField(
                              controller: _searchCtrl,
                              textInputAction: TextInputAction.search,
                              onChanged: (_) => setState(() {}),
                              onSubmitted: (_) => _load(),
                              decoration: InputDecoration(
                                hintText: '搜关键词、截图文字或大白话语义搜...',
                                prefixIcon: const Icon(Icons.search_rounded, size: 20),
                                suffixIcon: _searchCtrl.text.isNotEmpty
                                    ? IconButton(
                                        icon: const Icon(Icons.clear, size: 18),
                                        onPressed: () {
                                          _searchCtrl.clear();
                                          _load();
                                        },
                                      )
                                    : null,
                                filled: true,
                                fillColor: const Color(0xFFF3F4F6),
                                contentPadding: const EdgeInsets.symmetric(vertical: 0, horizontal: 12),
                                border: OutlineInputBorder(
                                  borderRadius: BorderRadius.circular(12),
                                  borderSide: BorderSide.none,
                                ),
                              ),
                            ),
                          ),
                          const SizedBox(width: 8),
                          FilledButton.tonalIcon(
                            onPressed: _searchCtrl.text.trim().isEmpty ? null : _runSemanticSearch,
                            icon: const Icon(Icons.auto_awesome, size: 16),
                            label: const Text('AI搜', style: TextStyle(fontSize: 12.5)),
                            style: FilledButton.styleFrom(
                              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 10),
                            ),
                          ),
                        ],
                      ),
                      if (_semanticMode && _expandedTerms.isNotEmpty) ...[
                        const SizedBox(height: 8),
                        Align(
                          alignment: Alignment.centerLeft,
                          child: Text(
                            '✨ 联想词：${_expandedTerms.take(6).join(" · ")}',
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(fontSize: 11.5, color: Color(0xFF6D28D9)),
                          ),
                        ),
                      ],
                      const SizedBox(height: 10),
                      SizedBox(
                        height: 34,
                        child: ListView.separated(
                          scrollDirection: Axis.horizontal,
                          itemCount: _filters.length,
                          separatorBuilder: (_, __) => const SizedBox(width: 8),
                          itemBuilder: (_, idx) {
                            final (code, label) = _filters[idx];
                            final selected = _selectedSource == code;
                            return ChoiceChip(
                              label: Text(label),
                              selected: selected,
                              visualDensity: VisualDensity.compact,
                              onSelected: (_) {
                                setState(() => _selectedSource = code);
                                _load();
                              },
                            );
                          },
                        ),
                      ),
                    ],
                  ),
                ),
                Expanded(
                  child: _loading
                      ? const Center(child: CircularProgressIndicator())
                      : _error != null
                          ? Center(
                              child: Padding(
                                padding: const EdgeInsets.all(24),
                                child: Column(
                                  mainAxisSize: MainAxisSize.min,
                                  children: [
                                    Text('连接异常：$_error', textAlign: TextAlign.center),
                                    const SizedBox(height: 12),
                                    FilledButton(onPressed: _load, child: const Text('重试')),
                                  ],
                                ),
                              ),
                            )
                          : _items.isEmpty
                              ? Center(
                                  child: Text(
                                    _showArchived ? '暂无已归档情报' : '还没有情报，点右下角「+ 录入」或从微信/B站转发吧！',
                                    style: const TextStyle(color: Color(0xFF6B7280)),
                                  ),
                                )
                              : RefreshIndicator(
                                  onRefresh: _load,
                                  child: ListView.separated(
                                    padding: const EdgeInsets.fromLTRB(16, 12, 16, 90),
                                    itemCount: _items.length,
                                    separatorBuilder: (_, __) => const SizedBox(height: 10),
                                    itemBuilder: (_, i) => _buildItemCard(_items[i]),
                                  ),
                                ),
                ),
              ],
            ),
    );
  }

  Widget _buildOnboardingCard() {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(28),
        child: Card(
          child: Padding(
            padding: const EdgeInsets.all(24),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                const Icon(Icons.hub_rounded, size: 48, color: AppTheme.primaryColor),
                const SizedBox(height: 12),
                const Text(
                  '欢迎使用 EchoBox',
                  style: TextStyle(fontSize: 19, fontWeight: FontWeight.w800),
                ),
                const SizedBox(height: 8),
                const Text(
                  '先前往「设置」页填入你的云服务器地址与访问密钥，即可开始接收微信、B站、小黑盒与截图的 AI 分块总结。',
                  textAlign: TextAlign.center,
                  style: TextStyle(color: Color(0xFF4B5563), height: 1.5),
                ),
                const SizedBox(height: 18),
                FilledButton.icon(
                  onPressed: widget.onOpenSettings,
                  icon: const Icon(Icons.settings_rounded),
                  label: const Text('去配置服务器'),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildItemCard(ItemSummary item) {
    final meta = AppTheme.sourceMeta(item.sourceType);
    final api = ref.read(apiClientProvider);
    final showStatusBadge = item.status != 'completed';

    return Card(
      child: InkWell(
        borderRadius: BorderRadius.circular(16),
        onTap: () async {
          await Navigator.push(
            context,
            MaterialPageRoute(builder: (_) => ItemDetailPage(itemId: item.id)),
          );
          _load();
        },
        child: Padding(
          padding: const EdgeInsets.all(14),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Container(
                    padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 3),
                    decoration: BoxDecoration(
                      color: meta.color.withAlpha(24),
                      borderRadius: BorderRadius.circular(6),
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Icon(meta.icon, size: 13, color: meta.color),
                        const SizedBox(width: 4),
                        Text(
                          meta.label,
                          style: TextStyle(
                            fontSize: 11.5,
                            fontWeight: FontWeight.w700,
                            color: meta.color,
                          ),
                        ),
                      ],
                    ),
                  ),
                  const SizedBox(width: 6),
                  Text(
                    item.category,
                    style: const TextStyle(fontSize: 11.5, color: Color(0xFF6B7280)),
                  ),
                  if (showStatusBadge) ...[
                    const SizedBox(width: 8),
                    Container(
                      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                      decoration: BoxDecoration(
                        color: AppTheme.statusColor(item.status).withAlpha(24),
                        borderRadius: BorderRadius.circular(6),
                      ),
                      child: Text(
                        AppTheme.statusLabel(item.status),
                        style: TextStyle(
                          fontSize: 11,
                          fontWeight: FontWeight.w600,
                          color: AppTheme.statusColor(item.status),
                        ),
                      ),
                    ),
                  ],
                  const Spacer(),
                  if (item.isStarred)
                    const Icon(Icons.star_rounded, size: 16, color: Color(0xFFF59E0B)),
                ],
              ),
              const SizedBox(height: 8),
              Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          item.parsedTitle ?? '处理中...',
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(
                            fontSize: 15.5,
                            fontWeight: FontWeight.w700,
                            height: 1.35,
                          ),
                        ),
                        if (item.summaryTldr != null && item.summaryTldr!.isNotEmpty) ...[
                          const SizedBox(height: 6),
                          Text(
                            item.summaryTldr!,
                            maxLines: 2,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(
                              fontSize: 13,
                              color: Color(0xFF4B5563),
                              height: 1.45,
                            ),
                          ),
                        ],
                        if (_semanticHits[item.id]?.reason.isNotEmpty == true) ...[
                          const SizedBox(height: 6),
                          Container(
                            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                            decoration: BoxDecoration(
                              color: const Color(0xFFF5F3FF),
                              borderRadius: BorderRadius.circular(6),
                            ),
                            child: Text(
                              '✨ ${_semanticHits[item.id]!.reason}',
                              style: const TextStyle(fontSize: 11.5, color: Color(0xFF6D28D9)),
                            ),
                          ),
                        ],
                      ],
                    ),
                  ),
                  if (item.thumbPath != null) ...[
                    const SizedBox(width: 12),
                    ClipRRect(
                      borderRadius: BorderRadius.circular(10),
                      child: Image.network(
                        api.mediaUrl(item.thumbPath!),
                        width: 68,
                        height: 68,
                        fit: BoxFit.cover,
                      ),
                    ),
                  ],
                ],
              ),
              if (item.tags.isNotEmpty) ...[
                const SizedBox(height: 8),
                Wrap(
                  spacing: 6,
                  runSpacing: 4,
                  children: item.tags
                      .take(4)
                      .map(
                        (t) => Text(
                          '#$t',
                          style: const TextStyle(fontSize: 11.5, color: Color(0xFF2563EB)),
                        ),
                      )
                      .toList(),
                ),
              ],
            ],
          ),
        ),
      ),
    );
  }
}
