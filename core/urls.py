from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView

from .tokens import MemberTokenObtainPairView
from .views import (
    AdvanceContributionReceiptCreateView,
    AdvanceContributionReceiptPreviewView,
    AdminMemberContributionsView,
    ContributionReceiptListCreateView,
    DashboardSummaryView,
    FundAccountBalanceView,
    InvestmentListCreateView,
    InvestmentProfitEntryCreateView,
    LoanListCreateView,
    LoanProductArchiveView,
    LoanProductListCreateView,
    LoanRepaymentCreateView,
    MemberContributionsView,
    MemberDeactivateView,
    MemberDetailView,
    MemberListCreateView,
    MemberLoansView,
    MemberPenaltiesView,
    MemberSummaryView,
    MeView,
    ObligationListView,
    OtherChargeListCreateView,
    PenaltyListView,
    SocialActivityRecordListCreateView,
    PenaltyWaiveView,
    ShareAdjustView,
)

urlpatterns = [
    # Auth
    path('auth/token/', MemberTokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('auth/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),

    # Members
    path('members/', MemberListCreateView.as_view(), name='member_list_create'),
    path('members/<uuid:pk>/', MemberDetailView.as_view(), name='member_detail'),
    path('members/<uuid:pk>/contributions/', AdminMemberContributionsView.as_view(), name='member_contributions'),
    path('members/<uuid:pk>/deactivate/', MemberDeactivateView.as_view(), name='member_deactivate'),

    # Shares
    path('shares/adjust/', ShareAdjustView.as_view(), name='share_adjust'),

    # Obligations
    path('obligations/', ObligationListView.as_view(), name='obligation_list'),

    # Penalties
    path('penalties/', PenaltyListView.as_view(), name='penalty_list'),
    path('penalties/<uuid:pk>/waive/', PenaltyWaiveView.as_view(), name='penalty_waive'),

    # Receipts
    path('receipts/', ContributionReceiptListCreateView.as_view(), name='receipt_list_create'),
    path('contributions/advance-receipt/preview/', AdvanceContributionReceiptPreviewView.as_view(), name='advance_receipt_preview'),
    path('contributions/advance-receipt/', AdvanceContributionReceiptCreateView.as_view(), name='advance_receipt_create'),

    # Investments
    path('investments/', InvestmentListCreateView.as_view(), name='investment_list_create'),
    path('investments/<uuid:pk>/profit-entries/', InvestmentProfitEntryCreateView.as_view(), name='investment_profit_entry_create'),

    # Loan Products
    path('loan-products/', LoanProductListCreateView.as_view(), name='loan_product_list_create'),
    path('loan-products/<uuid:pk>/archive/', LoanProductArchiveView.as_view(), name='loan_product_archive'),

    # Loans
    path('loans/', LoanListCreateView.as_view(), name='loan_list_create'),
    path('loans/<uuid:pk>/repayments/', LoanRepaymentCreateView.as_view(), name='loan_repayment_create'),

    # Dashboard
    path('dashboard/summary/', DashboardSummaryView.as_view(), name='dashboard_summary'),

    # Fund balances
    path('fund-accounts/balances/', FundAccountBalanceView.as_view(), name='fund_account_balances'),

    # Other charges
    path('other-charges/', OtherChargeListCreateView.as_view(), name='other_charge_list_create'),

    # Social activities
    path('social-activities/', SocialActivityRecordListCreateView.as_view(), name='social_activity_list_create'),

    # Member self-summary
    path('me/', MeView.as_view(), name='me'),
    path('me/summary/', MemberSummaryView.as_view(), name='member_me_summary'),
    path('me/contributions/', MemberContributionsView.as_view(), name='member_me_contributions'),
    path('me/loans/', MemberLoansView.as_view(), name='member_me_loans'),
    path('me/penalties/', MemberPenaltiesView.as_view(), name='member_me_penalties'),
]
