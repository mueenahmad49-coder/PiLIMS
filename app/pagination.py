from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response


class CustomPageNumberPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 1000
    page_query_param = "page"

    def paginate_queryset(self, queryset, request, view=None):
        if request.query_params.get("all") == "true":
            self.page = None
            return None
        return super().paginate_queryset(queryset, request, view)

    def get_paginated_response(self, data):
        if self.page is None:
            return Response({
                "total_records": len(data),
                "results": data,
            })

        return Response({
            "total_records": self.page.paginator.count,
            "total_pages": self.page.paginator.num_pages,
            "current_page": self.page.number,
            "page_size": self.get_page_size(self.request),
            "next": self.get_next_link(),
            "previous": self.get_previous_link(),
            "results": data,
        })


from rest_framework.filters import OrderingFilter
class CustomOrderingFilter(OrderingFilter):
    ordering_param = "ordering"
    
    def get_ordering(self, request, queryset, view):
        ordering = request.query_params.get(self.ordering_param)

        if ordering == "newest_to_oldest":
            return ["-created_at"]

        elif ordering == "oldest_to_newest":
            return ["created_at"]

        return super().get_ordering(request, queryset, view)

    

