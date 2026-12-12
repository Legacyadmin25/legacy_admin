from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views.generic import CreateView, UpdateView

from config.permissions import can_view_scheme, get_user_accessible_schemes, get_user_branches
from schemes.forms import SchemeForm
from schemes.models import Scheme


class TestSchemeCreateView(LoginRequiredMixin, CreateView):
    model = Scheme
    form_class = SchemeForm
    template_name = 'settings_app/scheme_setup.html'
    success_url = reverse_lazy('schemes:scheme_list')

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields['branch'].queryset = get_user_branches(self.request.user).order_by('name')
        return form

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['schemes'] = get_user_accessible_schemes(self.request.user).order_by('-id')
        return context

    def form_valid(self, form):
        self.object = form.save()
        messages.success(self.request, "Scheme created successfully!")
        return redirect(self.success_url)


class TestSchemeUpdateView(LoginRequiredMixin, UpdateView):
    model = Scheme
    form_class = SchemeForm
    template_name = 'settings_app/scheme_setup.html'
    success_url = reverse_lazy('schemes:scheme_list')

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        if not can_view_scheme(self.request.user, obj):
            raise PermissionDenied("You do not have permission to edit this scheme.")
        return obj

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields['branch'].queryset = get_user_branches(self.request.user).order_by('name')
        return form

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['schemes'] = get_user_accessible_schemes(self.request.user).order_by('-id')
        return context

    def form_valid(self, form):
        self.object = form.save()
        messages.success(self.request, "Scheme updated successfully!")
        return redirect(self.success_url)
