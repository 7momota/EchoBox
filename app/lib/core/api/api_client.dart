import 'dart:io';

import 'package:dio/dio.dart';

import 'package:echobox_app/core/storage/app_prefs.dart';
import 'package:echobox_app/models/models.dart';

class ApiClient {
  final AppPrefs prefs;
  late final Dio _dio;

  ApiClient(this.prefs) {
    _dio = Dio(
      BaseOptions(
        connectTimeout: const Duration(seconds: 15),
        receiveTimeout: const Duration(seconds: 60),
      ),
    );
    _dio.interceptors.add(
      InterceptorsWrapper(
        onRequest: (options, handler) {
          final base = prefs.serverUrl;
          if (base.isEmpty) {
            handler.reject(
              DioException(
                requestOptions: options,
                message: '请先在「设置」页配置 EchoBox 云服务器地址与访问密钥',
              ),
            );
            return;
          }
          options.baseUrl = base;
          options.headers['Authorization'] = 'Bearer ${prefs.accessToken}';
          handler.next(options);
        },
      ),
    );
  }

  String mediaUrl(String relPath) {
    final token = Uri.encodeQueryComponent(prefs.accessToken);
    return '${prefs.serverUrl}/api/v1/media/$relPath?token=$token';
  }

  Future<Map<String, dynamic>> health() async {
    final resp = await _dio.get<Map<String, dynamic>>('/health');
    return resp.data ?? {};
  }

  Future<void> ingestText({
    required String rawText,
    String? userNote,
    String connector = 'app_manual',
  }) async {
    await _dio.post('/api/v1/ingest', data: {
      'connector': connector,
      'raw_text': rawText,
      if (userNote != null && userNote.trim().isNotEmpty) 'user_note': userNote.trim(),
    });
  }

  Future<void> ingestImage({
    required File file,
    String? userNote,
    String connector = 'app_manual',
  }) async {
    final formData = FormData.fromMap({
      'file': await MultipartFile.fromFile(file.path, filename: 'upload.jpg'),
      'connector': connector,
      if (userNote != null && userNote.trim().isNotEmpty) 'user_note': userNote.trim(),
    });
    await _dio.post('/api/v1/ingest/media', data: formData);
  }

  Future<List<ItemSummary>> getItems({
    String? sourceType,
    String? q,
    bool? isArchived = false,
    bool? isStarred,
    int page = 1,
    int pageSize = 30,
  }) async {
    final resp = await _dio.get<Map<String, dynamic>>('/api/v1/items', queryParameters: {
      'page': page,
      'page_size': pageSize,
      if (sourceType != null && sourceType != 'all') 'source_type': sourceType,
      if (q != null && q.trim().isNotEmpty) 'q': q.trim(),
      if (isArchived != null) 'is_archived': isArchived,
      if (isStarred != null) 'is_starred': isStarred,
    });
    final list = resp.data?['items'] as List<dynamic>? ?? [];
    return list.map((e) => ItemSummary.fromJson(e as Map<String, dynamic>)).toList();
  }

  Future<SemanticSearchResult> semanticSearch({
    required String q,
    String? sourceType,
    bool? isArchived = false,
    int limit = 20,
  }) async {
    final resp = await _dio.get<Map<String, dynamic>>('/api/v1/items/semantic-search', queryParameters: {
      'q': q.trim(),
      'limit': limit,
      if (sourceType != null && sourceType != 'all') 'source_type': sourceType,
      if (isArchived != null) 'is_archived': isArchived,
    });
    return SemanticSearchResult.fromJson(resp.data ?? {});
  }

  Future<ItemDetail> getItemDetail(String itemId) async {
    final resp = await _dio.get<Map<String, dynamic>>('/api/v1/items/$itemId');
    return ItemDetail.fromJson(resp.data!);
  }

  Future<ItemDetail> updateItem(String itemId, Map<String, dynamic> patch) async {
    final resp = await _dio.patch<Map<String, dynamic>>('/api/v1/items/$itemId', data: patch);
    return ItemDetail.fromJson(resp.data!);
  }

  Future<void> retryItem(String itemId, {bool reparse = true}) async {
    await _dio.post('/api/v1/items/$itemId/retry', data: {'reparse': reparse});
  }

  Future<void> deleteItem(String itemId) async {
    await _dio.delete('/api/v1/items/$itemId');
  }

  Future<String> exportItemMarkdown(String itemId) async {
    final resp = await _dio.get<String>('/api/v1/items/$itemId/export');
    return resp.data ?? '';
  }

  Future<({ItemChatMessage userMessage, ItemChatMessage assistantMessage, bool usedVision})> chatWithItem(
    String itemId, {
    required String message,
    bool? includeImages,
  }) async {
    final resp = await _dio.post<Map<String, dynamic>>('/api/v1/items/$itemId/chat', data: {
      'message': message,
      if (includeImages != null) 'include_images': includeImages,
    });
    final data = resp.data ?? {};
    return (
      userMessage: ItemChatMessage.fromJson(data['user_message'] as Map<String, dynamic>),
      assistantMessage: ItemChatMessage.fromJson(data['assistant_message'] as Map<String, dynamic>),
      usedVision: data['used_vision'] as bool? ?? false,
    );
  }

  Future<void> clearItemChat(String itemId) async {
    await _dio.delete('/api/v1/items/$itemId/chat');
  }

  Future<List<DigestSummary>> getDigests({String? type}) async {
    final resp = await _dio.get<List<dynamic>>('/api/v1/digests', queryParameters: {
      if (type != null) 'type': type,
    });
    return (resp.data ?? [])
        .map((e) => DigestSummary.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<DigestDetail> getDigestDetail(String digestId) async {
    final resp = await _dio.get<Map<String, dynamic>>('/api/v1/digests/$digestId');
    return DigestDetail.fromJson(resp.data!);
  }

  Future<DigestDetail> generateDigest({
    required String digestType,
    String? periodKey,
    bool force = true,
  }) async {
    final resp = await _dio.post<Map<String, dynamic>>('/api/v1/digests/generate', data: {
      'digest_type': digestType,
      if (periodKey != null) 'period_key': periodKey,
      'force': force,
    });
    return DigestDetail.fromJson(resp.data!);
  }

  Future<String> exportDigestMarkdown(String digestId) async {
    final resp = await _dio.get<String>('/api/v1/digests/$digestId/export');
    return resp.data ?? '';
  }

  Future<List<TodoItem>> getTodos({String completed = 'all'}) async {
    final resp = await _dio.get<List<dynamic>>('/api/v1/todos', queryParameters: {
      'completed': completed,
    });
    return (resp.data ?? [])
        .map((e) => TodoItem.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<TodoItem> createTodo({required String title, String? dueHint}) async {
    final resp = await _dio.post<Map<String, dynamic>>('/api/v1/todos', data: {
      'title': title,
      if (dueHint != null && dueHint.isNotEmpty) 'due_hint': dueHint,
    });
    return TodoItem.fromJson(resp.data!);
  }

  Future<TodoItem> updateTodo(String todoId, Map<String, dynamic> patch) async {
    final resp = await _dio.patch<Map<String, dynamic>>('/api/v1/todos/$todoId', data: patch);
    return TodoItem.fromJson(resp.data!);
  }

  Future<void> deleteTodo(String todoId) async {
    await _dio.delete('/api/v1/todos/$todoId');
  }

  Future<Map<String, dynamic>> getSettings() async {
    final resp = await _dio.get<Map<String, dynamic>>('/api/v1/settings');
    return resp.data ?? {};
  }

  Future<Map<String, dynamic>> updateSettingsSection(
    String section,
    Map<String, dynamic> payload,
  ) async {
    final resp = await _dio.put<Map<String, dynamic>>('/api/v1/settings/$section', data: payload);
    return resp.data ?? {};
  }

  Future<Map<String, dynamic>> testConnection(String target) async {
    final resp = await _dio.post<Map<String, dynamic>>('/api/v1/settings/test', data: {
      'target': target,
    });
    return resp.data ?? {};
  }
}
