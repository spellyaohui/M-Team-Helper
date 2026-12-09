import httpx
from typing import Optional, Dict, Any, List
from urllib.parse import urlparse
from config import settings
from utils.logger import mteam_logger as logger
from utils.mteam_http import get_mteam_http_client
from utils.secret_box import decrypt_secret
from utils.url_safety import is_allowed_download_url

_MAX_DOWNLOAD_HOPS = 5


async def _download_following_allowed_hops(
    client: httpx.AsyncClient,
    url: str,
    base_url: str,
    timeout: float = 30.0,
):
    """逐步跟随重定向；每一跳发出前校验 http(s) + M-Team 白名单。"""
    current = url
    for _ in range(_MAX_DOWNLOAD_HOPS):
        if not is_allowed_download_url(current, base_url):
            host = urlparse(current).hostname or ""
            logger.warning("拒绝下载种子：主机不在允许列表: %s", host)
            return None
        response = await client.get(current, timeout=timeout, follow_redirects=False)
        if 300 <= response.status_code < 400:
            location = response.headers.get("Location")
            if not location:
                logger.warning("拒绝下载种子：重定向缺少 Location")
                return None
            current = str(response.url.join(location))
            continue
        return response
    logger.warning("拒绝下载种子：重定向次数过多")
    return None


class MTeamAPI:
    """M-Team API 客户端，使用 API Token 认证"""
    
    def __init__(self, api_key: str):
        self.api_key = decrypt_secret(api_key) or ""
        self.base_url = f"{settings.MTEAM_BASE_URL}/api"
        self.headers = {
            "x-api-key": self.api_key,
            "Accept": "application/json",
            "Content-Type": "application/json"
        }
    
    async def _request(self, endpoint: str, data: dict = None, use_form: bool = False) -> Dict[str, Any]:
        """发送 API 请求
        
        注意：M-Team API 要求用 data 参数传 JSON 字符串，而不是用 json 参数
        """
        import json
        import time
        if data is None:
            data = {}
        
        start_time = time.time()
        logger.debug(f"请求开始: {endpoint}")
        
        try:
            client = get_mteam_http_client()
            if use_form:
                headers = {**self.headers, "Content-Type": "application/x-www-form-urlencoded"}
                response = await client.post(
                    f"{self.base_url}/{endpoint}",
                    headers=headers,
                    data=data,
                )
            else:
                headers = {**self.headers}
                headers.pop("Content-Type", None)
                response = await client.post(
                    f"{self.base_url}/{endpoint}",
                    headers=headers,
                    content=json.dumps(data),
                )

            if response.status_code != 200:
                return {"success": False, "error": f"HTTP错误: {response.status_code}"}

            if not response.content:
                return {"success": False, "error": "API返回空响应"}

            try:
                result = response.json()
            except json.JSONDecodeError:
                content_preview = response.text[:200] if response.text else "(空)"
                return {"success": False, "error": f"API返回非JSON响应: {content_preview}"}

            if result.get("code") == "0":
                elapsed = time.time() - start_time
                logger.debug(f"请求成功: {endpoint}, 耗时: {elapsed:.2f}s")
                return {"success": True, "data": result.get("data")}
            else:
                elapsed = time.time() - start_time
                logger.warning(f"请求失败: {endpoint}, 耗时: {elapsed:.2f}s, 错误: {result.get('message')}")
                return {"success": False, "error": result.get("message", "API请求失败")}
                    
        except httpx.TimeoutException:
            return {"success": False, "error": "请求超时，请检查网络连接"}
        except httpx.ConnectError:
            return {"success": False, "error": "无法连接到M-Team服务器"}
        except Exception as e:
            logger.exception("M-Team API 请求异常: %s", e)
            return {"success": False, "error": "请求异常"}
    
    async def get_profile(self) -> Dict[str, Any]:
        """获取用户信息"""
        return await self._request("member/profile")
    
    async def search_torrents(
        self,
        page: int = 1,
        page_size: int = 100,
        mode: str = "normal",
        categories: List[str] = None,
        keyword: str = None,
        discount: str = None,  # FREE, PERCENT_50, _2X_FREE, _2X_PERCENT_50, _2X
        sort_field: str = "CREATED_DATE",
        sort_direction: str = "DESC"
    ) -> Dict[str, Any]:
        """搜索种子列表"""
        data = {
            "pageNumber": page,
            "pageSize": page_size,
            "mode": mode,
            "sortField": sort_field,
            "sortDirection": sort_direction
        }
        
        if categories:
            data["categories"] = categories
        
        if keyword:
            data["keyword"] = keyword
        
        if discount:
            data["discount"] = discount
        
        return await self._request("torrent/search", data)
    
    async def get_torrent_detail(self, torrent_id: str) -> Dict[str, Any]:
        """获取种子详情"""
        return await self._request("torrent/detail", {"id": torrent_id}, use_form=True)
    
    async def gen_download_token(self, torrent_id: str) -> Dict[str, Any]:
        """生成种子下载链接"""
        return await self._request("torrent/genDlToken", {"id": torrent_id}, use_form=True)
    
    async def download_torrent(self, torrent_id: str) -> Optional[bytes]:
        """下载种子文件"""
        result = await self.gen_download_token(torrent_id)
        if not result["success"]:
            return None
        
        download_url = result["data"]
        if not isinstance(download_url, str):
            return None
        client = get_mteam_http_client()
        response = await _download_following_allowed_hops(
            client, download_url, settings.MTEAM_BASE_URL
        )
        if response is not None and response.status_code == 200:
            return response.content
        return None

    async def get_categories(self) -> Dict[str, Any]:
        """获取种子分类列表
        
        注意：根据API文档，这个接口不需要mode参数，返回所有分类
        """
        return await self._request("torrent/categoryList")
    
    async def get_source_list(self) -> Dict[str, Any]:
        """获取来源列表"""
        return await self._request("torrent/sourceList")
    
    async def get_medium_list(self) -> Dict[str, Any]:
        """获取介质列表"""
        return await self._request("torrent/mediumList")
    
    async def get_standard_list(self) -> Dict[str, Any]:
        """获取标准列表"""
        return await self._request("torrent/standardList")
    
    async def get_video_codec_list(self) -> Dict[str, Any]:
        """获取视频编码列表"""
        return await self._request("torrent/videoCodecList")
    
    async def get_audio_codec_list(self) -> Dict[str, Any]:
        """获取音频编码列表"""
        return await self._request("torrent/audioCodecList")
    
    async def get_team_list(self) -> Dict[str, Any]:
        """获取制作组列表"""
        return await self._request("torrent/teamList")
    
    async def get_processing_list(self) -> Dict[str, Any]:
        """获取处理列表"""
        return await self._request("torrent/processingList")
    
    async def query_tracker_history(self, torrent_ids: List[str]) -> Dict[str, Any]:
        """查询种子的下载历史

        这个接口可以查询用户是否曾经下载过某些种子，
        用于避免重复下载已经下载过的种子。

        Args:
            torrent_ids: 种子 ID 列表

        Returns:
            包含 historyMap 的字典，key 是种子 ID，value 是下载历史信息
        """
        if not torrent_ids:
            return {"success": True, "data": {"historyMap": {}, "peerMap": {}}}

        import time
        payload = {
            "tids": torrent_ids,
            "_timestamp": int(time.time() * 1000)
        }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{self.base_url}/tracker/queryHistory",
                    headers={
                        "x-api-key": self.api_key,
                        "accept": "application/json, text/plain, */*",
                        "content-type": "application/json",
                    },
                    json=payload
                )

                if response.status_code != 200:
                    return {"success": False, "error": f"HTTP错误: {response.status_code}"}

                result = response.json()
                if result.get("code") == "0":
                    return {"success": True, "data": result.get("data", {})}
                else:
                    return {"success": False, "error": result.get("message", "查询失败")}

        except Exception as e:
            logger.exception("查询 tracker 历史异常: %s", e)
            return {"success": False, "error": "请求异常"}

    async def get_favorites(
        self,
        mode: str = "normal",
        page: int = 1,
        page_size: int = 100
    ) -> Dict[str, Any]:
        """获取收藏列表

        Args:
            mode: 模式（normal 或 adult）
            page: 页码
            page_size: 每页数量

        Returns:
            收藏种子列表
        """
        data = {
            "mode": mode,
            "onlyFav": 1,
            "visible": 1,
            "pageNumber": page,
            "pageSize": page_size
        }
        return await self._request("torrent/search", data)

    async def add_favorite(self, torrent_id: str) -> Dict[str, Any]:
        """添加收藏

        Args:
            torrent_id: 种子 ID

        Returns:
            操作结果
        """
        data = {
            "id": str(torrent_id),
            "make": "true"
        }

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                response = await client.post(
                    f"{self.base_url}/torrent/collection",
                    headers={"x-api-key": self.api_key},
                    data=data  # 使用 form-data 格式
                )

                if response.status_code != 200:
                    return {"success": False, "message": f"HTTP错误: {response.status_code}"}

                result = response.json()
                return {
                    "success": result.get("code") == "0",
                    "message": result.get("message", "操作失败")
                }
        except Exception as e:
            logger.exception("添加收藏异常: %s", e)
            return {"success": False, "message": "请求异常"}

    async def remove_favorite(self, torrent_id: str) -> Dict[str, Any]:
        """取消收藏

        Args:
            torrent_id: 种子 ID

        Returns:
            操作结果
        """
        data = {
            "id": str(torrent_id),
            "make": "false"
        }

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                response = await client.post(
                    f"{self.base_url}/torrent/collection",
                    headers={"x-api-key": self.api_key},
                    data=data  # 使用 form-data 格式
                )

                if response.status_code != 200:
                    return {"success": False, "message": f"HTTP错误: {response.status_code}"}

                result = response.json()
                return {
                    "success": result.get("code") == "0",
                    "message": result.get("message", "操作失败")
                }
        except Exception as e:
            logger.exception("取消收藏异常: %s", e)
            return {"success": False, "message": "请求异常"}


# 折扣类型映射
DISCOUNT_MAP = {
    "FREE": "免费",
    "PERCENT_50": "50%",
    "_2X_FREE": "2x免费",
    "_2X_PERCENT_50": "2x50%",
    "_2X": "2x上传",
    "NORMAL": "无优惠"
}

def parse_torrent(torrent: dict) -> dict:
    """解析种子数据为统一格式"""
    status = torrent.get("status", {})
    discount = status.get("discount", "NORMAL")
    discount_end_time = status.get("discountEndTime")
    
    # 检查是否有全站促销规则（promotionRule）
    # 如果全站促销比种子本身的促销更优惠，使用全站促销
    promotion_rule = status.get("promotionRule")
    if promotion_rule:
        rule_discount = promotion_rule.get("discount")
        rule_end_time = promotion_rule.get("endTime")
        
        # 促销优先级：FREE > _2X_FREE > PERCENT_50 > _2X > NORMAL
        discount_priority = {
            "FREE": 5,
            "_2X_FREE": 4,
            "PERCENT_50": 3,
            "_2X_PERCENT_50": 2,
            "_2X": 1,
            "NORMAL": 0
        }
        
        current_priority = discount_priority.get(discount, 0)
        rule_priority = discount_priority.get(rule_discount, 0)
        
        # 如果全站促销更优惠，使用全站促销
        if rule_priority > current_priority:
            discount = rule_discount
            discount_end_time = rule_end_time
    
    return {
        "id": torrent.get("id"),
        "name": torrent.get("name"),
        "small_descr": torrent.get("smallDescr"),
        "category": torrent.get("category"),
        "size": int(torrent.get("size", 0)),
        "size_gb": round(int(torrent.get("size", 0)) / (1024**3), 2),
        "seeders": int(status.get("seeders", 0)),
        "leechers": int(status.get("leechers", 0)),
        "completed": int(status.get("timesCompleted", 0)),
        "discount": discount,
        "discount_text": DISCOUNT_MAP.get(discount, discount),
        "discount_end_time": discount_end_time,  # 促销到期时间（ISO格式字符串或时间戳）
        "is_free": discount in ["FREE", "_2X_FREE"],
        "is_2x": discount in ["_2X", "_2X_FREE", "_2X_PERCENT_50"],
        "created_date": torrent.get("createdDate"),
        "imdb": torrent.get("imdb"),
        "imdb_rating": torrent.get("imdbRating"),
        "douban": torrent.get("douban"),
        "douban_rating": torrent.get("doubanRating"),
        "labels": torrent.get("labelsNew", []),
        "images": torrent.get("imageList", [])
    }

def parse_user_profile(data: dict) -> dict:
    """解析用户信息"""
    member_count = data.get("memberCount", {})
    member_status = data.get("memberStatus", {})
    
    return {
        "uid": data.get("id"),
        "username": data.get("username"),
        "email": data.get("email"),
        "uploaded": int(member_count.get("uploaded", 0)),
        "downloaded": int(member_count.get("downloaded", 0)),
        "ratio": float(member_count.get("shareRate", 0)),
        "bonus": float(member_count.get("bonus", 0)),
        "vip": member_status.get("vip", False),
        "last_login": member_status.get("lastLogin"),
        "last_browse": member_status.get("lastBrowse")
    }
