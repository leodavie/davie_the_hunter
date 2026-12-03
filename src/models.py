from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


class JobItem(BaseModel):
    """Chuẩn hóa một bài đăng Reddit hoặc tin tuyển dụng ATS."""

    id: str = Field(..., description="Khóa định danh duy nhất (vd: reddit:t3_abc hoặc mercor_explore:list_123)")
    source_type: Literal["reddit", "greenhouse", "lever", "ashby", "mercor_explore", "micro1"]
    platform: str = Field(..., description="Tên nguồn hiển thị (vd: r/mercor_ai, Mercor, Scale AI)")
    title: str
    url: str = Field(..., description="Link sạch đã loại bỏ tham số referral/tracking")
    raw_url: str = Field(default="", description="Link gốc ban đầu trước khi strip ref")
    external_urls: list[str] = Field(
        default_factory=list,
        description="Danh sách link ngoài sạch trích xuất từ nội dung bài Reddit (nếu có)",
    )
    content: str = Field(default="", description="Nội dung tóm tắt / mô tả công việc dạng plain text")
    location: str = Field(default="", description="Địa điểm làm việc (với ATS)")
    published_at: str = Field(default="")
    has_ref: bool = Field(default=False, description="True nếu bài gốc chứa tham số referral")


class AIJobEvaluation(BaseModel):
    """Schema JSON Structured Output trả về từ Gemini 2.5 Flash."""

    score: int = Field(..., description="Điểm chất lượng kèo từ 1 đến 10")
    category: Literal["paid_assessment", "new_project", "discussion", "spam"] = Field(
        ..., description="Phân loại tin"
    )
    pay_rate: str = Field(
        ..., description="Mức trả thù lao nếu có ghi trong bài (vd: '$25-$40/hr', '$50 flat', hoặc 'Không nêu rõ')"
    )
    vn_eligible: bool = Field(
        ..., description="True nếu ứng viên ngồi làm remote từ Việt Nam có khả năng nộp được (Global/VN/Multilingual/Remote không khóa US-UK)"
    )
    reason: str = Field(..., description="Giải thích ngắn gọn lý do chấm điểm và đánh giá vn_eligible")
    short_summary_vi: str = Field(
        ..., description="Tóm tắt đúng 2 dòng tiếng Việt súc tích lý do nên nộp gấp và yêu cầu chính"
    )
