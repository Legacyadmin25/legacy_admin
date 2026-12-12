from django.shortcuts import render, redirect, get_object_or_404
from django.views.generic import ListView, CreateView, UpdateView, DeleteView
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib import messages
from django.urls import reverse_lazy
from django.http import HttpResponse
from django.contrib.auth.models import Group
from django.db.models import Q
from django.core.exceptions import PermissionDenied
import csv
from settings_app.models import Agent
from schemes.models import Scheme
from settings_app.forms import AgentForm
from django.contrib.auth.decorators import login_required  # <-- Add this import
import csv
from config.permissions import can_manage_agents, can_manage_agent_signup_links, get_user_accessible_schemes, user_has_role


# ─── Agent List View ───────────────────────────────────────────────────────
class AgentListView(LoginRequiredMixin, ListView):
    model = Agent
    template_name = 'settings_app/agent_list.html'
    context_object_name = 'agents'
    paginate_by = 10

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        ctx['schemes'] = get_user_accessible_schemes(user)
        ctx['can_add_agent'] = can_manage_agents(user)
        ctx['can_manage_agent_links'] = can_manage_agent_signup_links(user)
        return ctx

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        search_query = self.request.GET.get('q', '')
        
        # Filter by search query
        if search_query:
            queryset = queryset.filter(
                Q(full_name__icontains=search_query) |
                Q(surname__icontains=search_query) |
                Q(email__icontains=search_query) |
                Q(contact_number__icontains=search_query) |
                Q(scheme__name__icontains=search_query)
            )
        
        # Filter by user role
        if user.is_superuser:
            return queryset.select_related('scheme')
        accessible_schemes = get_user_accessible_schemes(user)
        if accessible_schemes.exists():
            return queryset.filter(scheme__in=accessible_schemes).select_related('scheme')
        return queryset.none()


# ─── Agent Create View ───────────────────────────────────────────────────────
class AgentCreateView(LoginRequiredMixin, CreateView):
    model = Agent
    form_class = AgentForm
    template_name = 'settings_app/agent_setup.html'
    success_url = reverse_lazy('settings:agent')

    def dispatch(self, request, *args, **kwargs):
        if not can_manage_agents(request.user):
            raise PermissionDenied("You do not have permission to create agents.")
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        form.save()
        messages.success(self.request, "Agent created successfully.")
        return redirect(self.success_url)


# ─── Agent Update View ───────────────────────────────────────────────────────
class AgentUpdateView(LoginRequiredMixin, UpdateView):
    model = Agent
    form_class = AgentForm
    template_name = 'settings_app/agent_setup.html'
    success_url = reverse_lazy('settings:agent')

    def dispatch(self, request, *args, **kwargs):
        if not can_manage_agents(request.user):
            raise PermissionDenied("You do not have permission to edit agents.")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        user = self.request.user
        if user.is_superuser:
            return Agent.objects.all()
        accessible_schemes = get_user_accessible_schemes(user)
        if accessible_schemes.exists():
            return Agent.objects.filter(scheme__in=accessible_schemes)
        return Agent.objects.none()

    def form_valid(self, form):
        messages.success(self.request, "Agent updated successfully.")
        return super().form_valid(form)


# ─── Agent Delete View ───────────────────────────────────────────────────────
class AgentDeleteView(LoginRequiredMixin, DeleteView):
    model = Agent
    template_name = 'settings_app/agent_confirm_delete.html'
    success_url = reverse_lazy('settings:agent')

    def dispatch(self, request, *args, **kwargs):
        if not can_manage_agents(request.user):
            raise PermissionDenied("You do not have permission to delete agents.")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return get_agents_based_on_permissions(self.request.user)

    def delete(self, request, *args, **kwargs):
        messages.success(self.request, "Agent deleted successfully.")
        return super().delete(request, *args, **kwargs)


def _attach_live_diy_links(agents, request):
    """Attach request-aware short and full DIY signup links to an iterable of Agent objects."""
    agent_list = list(agents)
    for ag in agent_list:
        ag.live_short_diy_link = ag.get_short_diy_link(request)
        ag.live_full_diy_link = ag.get_full_diy_link(request)
    return agent_list


# ─── Agent Setup View (Create/Edit/List) ───────────────────────────────────────
@login_required
def agent_setup(request, pk=None):
    user = request.user
    if not can_manage_agents(user):
        raise PermissionDenied("You do not have permission to manage agents.")

    instance = None
    edit_mode = bool(pk)
    schemes = get_user_accessible_schemes(user)
    
    # Handle editing an existing agent
    if pk:
        instance = get_object_or_404(Agent, pk=pk)
        
        # Check permissions
        if not (user.is_superuser or user_has_role(user, 'Administrator')) and not can_manage_agent_signup_links(user, instance):
            raise PermissionDenied("You don't have permission to edit this agent.")
    
    # Handle form submission
    if request.method == 'POST':
        form = AgentForm(request.POST, instance=instance, user=request.user)
        if form.is_valid():
            try:
                agent = form.save()
                messages.success(request, f"Agent '{agent.full_name}' {'updated' if edit_mode else 'created'} successfully!")
                return redirect('settings:agent')
            except Exception as e:
                messages.error(request, f"Error saving agent: {str(e)}")
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{field}: {error}")
    else:
        form = AgentForm(instance=instance, user=user)
    
    # Get agents for the list view with live request-host DIY URLs
    agents = _attach_live_diy_links(get_agents_based_on_permissions(user), request)
    is_edit_page = 'add' in request.path or pk is not None
    
    context = {
        'agents': agents,
        'schemes': schemes,
        'can_add_agent': can_manage_agents(user),
        'can_manage_agent_links': can_manage_agent_signup_links(user),
        'form': form,
        'edit_mode': edit_mode,
        'is_edit_page': is_edit_page,
        'edit_short_diy_link': instance.get_short_diy_link(request) if instance else None,
        'edit_full_diy_link': instance.get_full_diy_link(request) if instance else None,
    }
    
    return render(request, 'settings_app/agent_setup.html', context)


# ─── Agent Create View ─────────────────────────────────────────────
@login_required
def agent_create(request):
    user = request.user
    if not can_manage_agents(user):
        raise PermissionDenied("You do not have permission to create agents.")

    schemes = get_user_accessible_schemes(user)
    
    # Handle form submission
    if request.method == 'POST':
        form = AgentForm(request.POST, user=request.user)
        if form.is_valid():
            try:
                agent = form.save(commit=False)
                # Set created_by for new agents
                agent.created_by = user
                agent.save()
                form.save_m2m()  # Save many-to-many fields if any
                
                messages.success(request, f"Agent '{agent.full_name}' created successfully!")
                return redirect('settings:agent')
            except Exception as e:
                messages.error(request, f"Error saving agent: {str(e)}")
        else:
            # Log form errors for debugging
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{field}: {error}")
    else:
        # Create a new form for the agent create page
        form = AgentForm(user=user)
    
    context = {
        'schemes': schemes,
        'can_add_agent': can_manage_agents(user),
        'can_manage_agent_links': can_manage_agent_signup_links(user),
        'form': form,
        'edit_mode': False,  # This is a create page, not edit
        'is_edit_page': True  # This is an edit page (as opposed to list view)
    }
    
    return render(request, 'settings_app/agent_setup_new.html', context)


# ─── Agent Edit View ─────────────────────────────────────────────
@login_required
def agent_edit(request, pk):
    user = request.user
    if not can_manage_agents(user):
        raise PermissionDenied("You do not have permission to edit agents.")

    schemes = get_user_accessible_schemes(user)
    
    # Get the agent instance
    instance = get_object_or_404(Agent, pk=pk)
    
    # Check permissions
    if not user.is_superuser and not can_manage_agent_signup_links(user, instance):
        raise PermissionDenied("You don't have permission to edit this agent.")
    
    # Handle form submission
    if request.method == 'POST':
        form = AgentForm(request.POST, instance=instance, user=request.user)
        if form.is_valid():
            try:
                agent = form.save()
                messages.success(request, f"Agent '{agent.full_name}' updated successfully!")
                return redirect('settings:agent')
            except Exception as e:
                messages.error(request, f"Error saving agent: {str(e)}")
        else:
            # Log form errors for debugging
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{field}: {error}")
    else:
        # Create a form for editing the agent
        form = AgentForm(instance=instance, user=user)
    
    context = {
        'schemes': schemes,
        'can_add_agent': can_manage_agents(user),
        'can_manage_agent_links': can_manage_agent_signup_links(user),
        'form': form,
        'edit_mode': True,
        'is_edit_page': True,
        'edit_short_diy_link': instance.get_short_diy_link(request),
        'edit_full_diy_link': instance.get_full_diy_link(request),
    }
    
    return render(request, 'settings_app/agent_setup_new.html', context)


# ─── Helper function to handle agent permissions ─────────────────────────────
def get_agents_based_on_permissions(user):
    if user.is_superuser or user_has_role(user, 'Administrator'):
        return Agent.objects.select_related('scheme').all()
    accessible_schemes = get_user_accessible_schemes(user)
    if accessible_schemes.exists():
        return Agent.objects.filter(scheme__in=accessible_schemes).select_related('scheme')
    return Agent.objects.none()


# ─── Bulk Agent Actions ─────────────────────────────────────────────────────
@login_required
def bulk_agent_actions(request):
    if not can_manage_agents(request.user):
        raise PermissionDenied("You do not have permission to manage agents.")

    action = request.POST.get("action")
    agent_ids = request.POST.getlist("agent_ids")
    scheme_id = request.POST.get("scheme_id")

    if not agent_ids:
        messages.warning(request, "No agents selected.")
        return redirect("settings:agent")

    agents = get_agents_based_on_permissions(request.user).filter(id__in=agent_ids)

    if action == "deactivate":
        agents.update(user=None)
        messages.success(request, f"{agents.count()} agent(s) deactivated.")
    elif action == "assign_scheme":
        if scheme_id:
            accessible_schemes = get_user_accessible_schemes(request.user)
            scheme = get_object_or_404(accessible_schemes, id=scheme_id)
            agents.update(scheme=scheme)
            messages.success(request, f"Assigned {agents.count()} agent(s) to scheme: {scheme.name}")
        else:
            messages.error(request, "No scheme selected.")

    return redirect("settings:agent")


# ─── Export Agents to CSV ───────────────────────────────────────────────────
@login_required
def export_agents_csv(request):
    if not can_manage_agents(request.user):
        raise PermissionDenied("You do not have permission to export agents.")

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="agents.csv"'
    writer = csv.writer(response)
    writer.writerow([
        'Full Name', 'Surname', 'Scheme', 'Commission %', 'Rand Value', 'Contact', 'Email'
    ])

    for agent in get_agents_based_on_permissions(request.user):
        writer.writerow([
            agent.full_name, agent.surname,
            agent.scheme.name if agent.scheme else '',
            agent.commission_percentage or '',
            agent.commission_rand_value or '',
            agent.contact_number, agent.email,
        ])

    return response


# ─── Agent Regenerate DIY Token ─────────────────────────────────────────────
@login_required
def regenerate_diy_token(request, agent_id):
    agent = get_object_or_404(Agent, pk=agent_id)
    if not can_manage_agent_signup_links(request.user, agent):
        raise PermissionDenied("You do not have permission to manage this agent's signup link.")

    agent.revoke_diy_token()
    agent.generate_diy_token()
    messages.success(request, f"New DIY token generated for {agent.full_name}.")
    # Redirect back to the edit page instead of the list view
    return redirect('settings:agent_edit', pk=agent_id)
